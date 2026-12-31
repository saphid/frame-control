"""In-place updates of imported native apps: the real scripts against a synthetic Frame, no network."""
import sandbox  # noqa: F401
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import mmap
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
import zipfile

from test_frame_existing import build_shortcuts_vdf, make_synthetic_headset, snapshot_tree
import frame_android
import frame_existing
import frame_host
import frame_import_release as release
import frame_webinstall
import server

LINK = frame_existing.UPDATE_LINKS["frameplayerx.sh"]
OTHER = "https://apps.example.org/moon/frame-control.json"


def build(version, extra=(), top="frameplayerx/", exe="frameplayerx.sh", *, executables=()):
    out = io.BytesIO()
    files = {exe: "#!/bin/sh\necho " + version, "frameplayerx": "binary " + version,
             "lib/libavcodec.so": "codec " + version, "VERSION": version + "\n", **dict(extra)}
    with zipfile.ZipFile(out, "w") as z:
        for name, text in files.items():
            if text is None:
                continue
            info = zipfile.ZipInfo(top + name)
            mode = 0o755 if name in (exe, "frameplayerx", *executables) else 0o644
            info.external_attr = (stat.S_IFREG | mode) << 16
            z.writestr(info, text)
    return out.getvalue()


def with_directories(data, *paths):
    """Append explicit ZIP directories, including on Python versions before ZipFile.mkdir."""
    out = io.BytesIO(data)
    with zipfile.ZipFile(out, "a") as z:
        for path in paths:
            entry = zipfile.ZipInfo(path + "/")
            entry.external_attr = ((stat.S_IFDIR | 0o755) << 16) | 0x10
            z.writestr(entry, b"")
    return out.getvalue()


class Versions(unittest.TestCase):
    def test_order(self):
        order = ["1.0.0-beta.2", "v1.0.0-beta.10", "1.0.0-rc", "v1.0.0", "1.0.1", "1.1", "1.10.0"]
        keys = [release.version_key(v) for v in order]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(release.version_key("1.1"), release.version_key("v1.1.0+build.5"))
        for bad in ("", None, "latest", "1", "1.0.0; rm", "2026-12-30"):
            self.assertIsNone(release.version_key(bad), bad)

    def test_links(self):
        wrapped = "frame-control://install?manifest=https%3A%2F%2Fapps.example.org%2Fmoon%2Fframe-control.json"
        self.assertEqual(release.manifest_url(f" {wrapped}\n"), OTHER)
        self.assertEqual(release.manifest_url(OTHER), OTHER)
        for bad in ("", None, "frame-control://install?url=https://a.example/x.zip", "frame-control://other?manifest=x"):
            with self.assertRaises(release.FrameError):
                release.manifest_url(bad)


@unittest.skipUnless(sys.platform == "linux", "the Frame's Linux file system calls")
class ImportedRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.hs = make_synthetic_headset(self.root / "device")
        self.home = self.hs["home"]
        self.folder = self.home / "frameplayerx"
        self.install(build("1.0.0-beta.4"))
        (self.folder / "my-videos.txt").write_text("mine")
        (self.folder / "lib/plugin.link").symlink_to("libavcodec.so")
        self.shortcut(self.folder / "frameplayerx.sh")
        self.account = "111111"
        self.cef_shortcuts = []
        self.device, self.zip = "unit-a", build("1.0.0", {"lib/new.so": "new"})
        self.manifest = {}
        self.addCleanup(release.clear_plans)
        self.addCleanup(frame_existing.clear_scans)
        self.patch(mock.patch.dict(os.environ, FRAME_CONTROL_DATA_DIR=str(self.root / "data")))
        self.patch(mock.patch.object(server, "ensure_master"))
        self.patch(mock.patch.object(server, "LOCAL", False))
        self.patch(mock.patch.object(server, "_active_device_id", side_effect=lambda: self.device))
        self.patch(mock.patch.object(frame_android, "ssh", side_effect=self.ssh))
        self.patch(mock.patch.object(frame_android, "_copy", side_effect=self.copy))
        self.fetched = self.patch(mock.patch.object(frame_webinstall, "fetch_manifest", side_effect=self.fetch))
        self.download = self.patch(mock.patch.object(frame_webinstall, "download", side_effect=self.save))
        self.item = self.import_app("FramePlayerX")

    def patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def install(self, data):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            z.extractall(self.home)

    def shortcut(self, launcher, name="FramePlayerX", appid=3200000301):
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(
            [{"appid": appid, "name": name, "exe": f'"{launcher}"', "start_dir": f'"{launcher.parent}"'}]))

    def import_app(self, name):
        scan = server.imported_action({"action": "scan"})
        self.headset = scan["target"]["headset_id"]
        item = next(c for c in scan["candidates"] if c["name"] == name)
        result = server.imported_action({"action": "import", "scan_token": scan["scan_token"], "ids": [item["id"]]})
        self.revision = result["imported"][0]["update_revision"]
        return item["id"]

    def ssh(self, cmd, input=None, timeout=120):
        if input:
            input = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
            cef = dict(running=True, active_account=self.account, running_appids=[], shortcuts=self.cef_shortcuts)
            input = input.replace("cef = _cef_probe()", f"cef = {cef!r}")
        env = dict(os.environ, HOME=str(self.home), PATH=str(self.hs["bin"]) + os.pathsep + os.environ["PATH"])
        p = subprocess.run(["sh", "-c", cmd], input=input, capture_output=True, text=True, env=env, cwd=self.home,
                           timeout=60, **({} if input else {"stdin": None}))
        if p.returncode:
            raise frame_android.FrameError((p.stderr or p.stdout).strip())
        return p.stdout

    def copy(self, src, dest, **_kw):
        shutil.copy(src, self.home / dest)

    def fetch(self, url, allow_local):
        version = self.manifest.get("tag", "v1.0.0")
        return frame_webinstall.parse_manifest({
            "schema": "frame-control.install/v1", "name": "FramePlayerX", **self.manifest.get("top", {}),
            "files": [{"url": f"https://github.com/o/r/releases/download/{version}/app-aarch64.zip",
                       "sha256": hashlib.sha256(self.zip).hexdigest(), "size": len(self.zip),
                       "exe": "frameplayerx/frameplayerx.sh", **self.manifest.get("file", {})}]})

    def save(self, plan, folder, progress=None, **_kw):
        path = Path(folder, plan["file"])
        path.write_bytes(self.zip)
        progress(1, 2)
        return str(path)

    def check(self, **body):
        result = server.imported_action({"action": "check-release", "id": self.item, "headset_id": self.headset,
                                         "update_revision": self.revision, **body})
        self.revision = result["update_revision"]
        return result

    def apply(self, found):
        return release.apply(release.take(found["token"], self.item, self.headset), device_id=self.device)

    def refuses(self, pattern, call):
        """call fails with a message, and nothing on the Frame has changed."""
        before = snapshot_tree(self.home)
        with self.assertRaisesRegex((server.Failure, frame_android.FrameError), pattern):
            call()
        self.assertEqual(before, snapshot_tree(self.home))

    def test_update_keeps_shortcut_added_files_and_previous_version(self):
        old = snapshot_tree(self.folder)
        steam = self.hs["acct1_vdf"].read_bytes()
        before = snapshot_tree(self.home)
        found = self.check()
        self.assertEqual((found["current"], found["available"], found["folder"], found["host"]),
                         ("1.0.0-beta.4", "v1.0.0", "~/frameplayerx", "github.com"))
        self.fetched.assert_called_once_with(LINK, False)
        self.download.assert_not_called()
        self.assertEqual(before, snapshot_tree(self.home))

        self.assertIn("Updated FramePlayerX to v1.0.0", self.apply(found)["message"])
        self.assertEqual((self.folder / "VERSION").read_text(), "1.0.0\n")
        self.assertEqual((self.folder / "lib/new.so").read_text(), "new")
        self.assertEqual((self.folder / "my-videos.txt").read_text(), "mine")
        self.assertEqual(os.readlink(self.folder / "lib/plugin.link"), "libavcodec.so")
        self.assertTrue(os.access(self.folder / "frameplayerx.sh", os.X_OK))
        self.assertTrue(os.access(self.folder / "frameplayerx", os.X_OK))
        self.assertEqual(old, snapshot_tree(self.home / "frameplayerx.frame-control-backup"))
        self.assertEqual(steam, self.hs["acct1_vdf"].read_bytes())
        self.assertFalse(list(self.home.glob(".frameplayerx.frame-update-*")))
        self.assertFalse(list((self.home / ".cache").glob("*.zip")))
        # Same launcher, so the import is still valid, and there is nothing newer now.
        self.assertIn("is up to date", self.check()["message"])
        with self.assertRaises(frame_existing.ConflictError):
            self.apply(found)

        # The next update replaces that backup.
        self.zip, self.manifest = build("1.1.0"), {"tag": "v1.1.0"}
        self.apply(self.check())
        self.assertEqual((self.home / "frameplayerx.frame-control-backup/VERSION").read_text(), "1.0.0\n")
        self.assertEqual((self.folder / "my-videos.txt").read_text(), "mine")

    def test_unrelated_hidden_folder_survives_an_update(self):
        sibling = self.home / ".frameplayerx.frame-update-recovered"
        sibling.mkdir()
        (sibling / "notes").write_text("mine")
        before = snapshot_tree(sibling)
        self.apply(self.check())
        self.assertEqual(snapshot_tree(sibling), before)

    def moon_release(self, version):
        self.manifest["tag"] = "v" + version
        self.zip = build(version, {"frameplayerx": None}, top="Moon/", exe="run.sh")
        return self.check(link=OTHER)

    def test_rotation_does_not_strand_read_only_libraries(self):
        self.import_moon()
        (self.folder / "run.sh").chmod(0o755)
        outside = self.home / ".Moon.frame-update-recovered"
        outside.mkdir()
        (outside / "mine").write_text("unrelated")
        (self.folder / "lib/link").symlink_to(outside, target_is_directory=True)
        outside.chmod(0o500)
        (self.folder / "lib").chmod(0o500)
        backup = self.home / "Moon.frame-control-backup"
        previous = "1.0.0"
        for version in ("2.0.0", "3.0.0", "4.0.0"):
            inode = self.folder.stat().st_ino
            self.assertIn("Updated Moon", self.apply(self.moon_release(version))["message"])
            self.assertEqual(backup.stat().st_ino, inode)
            for folder, expected in ((self.folder, version), (backup, previous)):
                self.assertEqual((folder / "lib/libavcodec.so").read_text(), "codec " + expected)
                self.assertEqual(stat.S_IMODE((folder / "lib").stat().st_mode), 0o500)
                self.assertEqual(os.readlink(folder / "lib/link"), str(outside))
            self.assertEqual((outside / "mine").read_text(), "unrelated")
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o500)
            with self.subTest(version=version):
                self.assertEqual(list(self.home.glob(".Moon.frame-update-*")), [outside])
            previous = version

    def test_failed_swaps_remove_only_the_read_only_stage(self):
        self.import_moon()
        (self.folder / "lib").chmod(0o500)
        inode = self.folder.stat().st_ino
        before = snapshot_tree(self.folder)
        swap = "        exchange(staged, ROOT)\n"
        self.assertIn(swap, release._REMOTE)
        failed = release._REMOTE.replace(swap, "        raise OSError(28, 'No space left on device')\n")
        for attempt in range(2):
            with mock.patch.object(release, "_REMOTE", failed), self.assertRaisesRegex(frame_android.FrameError, "No space"):
                self.apply(self.moon_release("2.0.0"))
            self.assertEqual(self.folder.stat().st_ino, inode)
            self.assertEqual(snapshot_tree(self.folder), before)
            self.assertEqual(stat.S_IMODE((self.folder / "lib").stat().st_mode), 0o500)
            with self.subTest(attempt=attempt):
                self.assertFalse(list(self.home.glob(".Moon.frame-update-*")))

    def test_failed_swap_removes_stage_with_read_only_root(self):
        self.import_moon()
        inode = self.folder.stat().st_ino
        found = self.moon_release("2.0.0")
        swap = "        exchange(staged, ROOT)\n"
        failed = release._REMOTE.replace(swap, "        os.chmod(staged, 0o500)\n        raise OSError(28, 'No space')\n")
        with mock.patch.object(release, "_REMOTE", failed), self.assertRaisesRegex(frame_android.FrameError, "No space"):
            self.apply(found)
        self.assertEqual(self.folder.stat().st_ino, inode)
        self.assertFalse(list(self.home.glob(".Moon.frame-update-*")))

    def test_read_only_app_root_stays_restricted_through_update_and_rotation(self):
        self.import_moon()
        (self.folder / "run.sh").chmod(0o755)
        self.folder.chmod(0o500)
        backup = self.home / "Moon.frame-control-backup"
        for old, new in (("1.0.0", "2.0.0"), ("2.0.0", "3.0.0")):
            inode = self.folder.stat().st_ino
            self.apply(self.moon_release(new))
            self.assertEqual(backup.stat().st_ino, inode)
            for folder, version in ((self.folder, new), (backup, old)):
                self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o500)
                self.assertEqual(subprocess.check_output([str(folder / "run.sh")], cwd=self.home),
                                 (version + "\n").encode())
            self.assertFalse(list(self.home.glob(".Moon.frame-update-*")))

    def test_failed_swap_never_cleans_a_substituted_stage(self):
        self.import_moon()
        swap = "        exchange(staged, ROOT)\n"
        replacement = ('        os.rename(staged, ROOT + ".moved")\n'
                       '        os.mkdir(staged)\n'
                       '        with open(os.path.join(staged, "mine"), "w") as f: f.write("keep")\n'
                       '        os.chmod(staged, 0o500)\n'
                       '        raise OSError(28, "No space")\n')
        with mock.patch.object(release, "_REMOTE", release._REMOTE.replace(swap, replacement)):
            with self.assertRaisesRegex(frame_android.FrameError, "No space") as error:
                self.apply(self.moon_release("2.0.0"))
        unknown, = self.home.glob(".Moon.frame-update-*")
        self.assertIn(unknown.name, str(error.exception))
        self.assertEqual((unknown / "mine").read_text(), "keep")
        self.assertEqual(stat.S_IMODE(unknown.stat().st_mode), 0o500)

    def test_superseded_backup_changed_during_rotation_is_not_discarded(self):
        self.import_moon()
        (self.folder / "lib").chmod(0o500)
        self.apply(self.moon_release("2.0.0"))
        swap = "        exchange(path, BACKUP)\n"
        change = '        with open(os.path.join(path, "mine"), "w") as f: f.write("keep")\n'
        changed = release._REMOTE.replace(swap, swap + change)
        with mock.patch.object(release, "_REMOTE", changed):
            message = self.apply(self.moon_release("3.0.0"))["message"]
        old, = self.home.glob(".Moon.frame-update-*")
        self.assertIn("Updated Moon", message)
        self.assertIn(old.name, message)
        self.assertEqual((old / "mine").read_text(), "keep")
        self.assertEqual(stat.S_IMODE((old / "lib").stat().st_mode), 0o500)
        self.assertEqual((self.home / "Moon.frame-control-backup/VERSION").read_text(), "2.0.0\n")

    def test_cleanup_error_reports_leftover_without_masking_outcome(self):
        self.import_moon()
        self.apply(self.moon_release("2.0.0"))
        sync = "        os.sync()\n"
        swap = "        exchange(staged, ROOT)\n"
        self.assertIn(sync, release._REMOTE)
        self.assertIn(swap, release._REMOTE)
        blocked = release._REMOTE.replace(sync, "        def denied(*a, **kw): raise PermissionError(13, 'Denied')\n"
                                                "        os.unlink = denied\n")
        failed = blocked.replace(swap, "        raise OSError(28, 'No space left on device')\n")
        with mock.patch.object(release, "_REMOTE", failed):
            with self.assertRaisesRegex(frame_android.FrameError, "No space") as error:
                self.apply(self.moon_release("3.0.0"))
        stage, = self.home.glob(".Moon.frame-update-*")
        with self.subTest("failed before swap"):
            self.assertIn(stage.name, str(error.exception))
        self.assertEqual((self.folder / "VERSION").read_text(), "2.0.0\n")
        with mock.patch.object(release, "_REMOTE", blocked):
            message = self.apply(self.moon_release("3.0.0"))["message"]
        old, = set(self.home.glob(".Moon.frame-update-*")) - {stage}
        self.assertIn("Updated Moon", message)
        self.assertIn("Moon.frame-control-backup", message)
        self.assertEqual((self.folder / "VERSION").read_text(), "3.0.0\n")
        self.assertEqual((self.home / "Moon.frame-control-backup/VERSION").read_text(), "2.0.0\n")
        self.assertIn(old.name, message)

    def test_backup_name_alone_does_not_authorize_replacement(self):
        sibling = self.home / "frameplayerx.frame-control-backup"
        sibling.mkdir()
        (sibling / "notes").write_text("mine")
        self.refuses("backup|folder", lambda: self.apply(self.check()))

    def test_interrupted_exchange_keeps_previous_install_through_failed_retry(self):
        (self.folder / "lib").chmod(0o500)
        previous = snapshot_tree(self.folder)
        swap = "        exchange(staged, ROOT)\n"
        self.assertIn(swap, release._REMOTE)
        crash = release._REMOTE.replace(swap, swap + "        os._exit(1)\n")
        with mock.patch.object(release, "_REMOTE", crash), self.assertRaises(frame_android.FrameError):
            self.apply(self.check())
        self.assertEqual((self.folder / "VERSION").read_text(), "1.0.0\n")
        pending, = self.home.glob(".frameplayerx.frame-update-*")
        inode = pending.stat().st_ino
        self.assertEqual(stat.S_IMODE((pending / "lib").stat().st_mode), 0o500)

        self.zip, self.manifest = build("1.1.0"), {"tag": "v1.1.0"}
        failed = release._REMOTE.replace(swap, "        raise OSError(28, 'No space left on device')\n")
        with mock.patch.object(release, "_REMOTE", failed), self.assertRaises((server.Failure, frame_android.FrameError)):
            self.apply(self.check())
        backup = self.home / "frameplayerx.frame-control-backup"
        self.assertEqual(snapshot_tree(backup), previous)
        self.assertEqual(backup.stat().st_ino, inode)
        self.assertEqual(stat.S_IMODE((backup / "lib").stat().st_mode), 0o500)
        self.assertFalse(list(self.home.glob(".frameplayerx.frame-update-*")))

    def test_lost_response_after_publication_explains_how_to_check_the_result(self):
        found = self.check()
        before = snapshot_tree(self.folder)

        def disconnect(cmd, **kw):
            result = self.ssh(cmd, **kw)
            if '"result": "updated"' in result:
                raise frame_host.link_failure(frame_android.FrameError("Connection closed"))
            return result

        with mock.patch.object(frame_android, "ssh", side_effect=disconnect):
            with self.assertRaisesRegex(frame_android.FrameError, "Check for updates"):
                self.apply(found)
        self.assertEqual(snapshot_tree(self.home / "frameplayerx.frame-control-backup"), before)
        self.assertNotIn("token", self.check())

    def test_check_identifies_pending_previous_version_when_older_backup_is_visible(self):
        self.apply(self.check())
        self.zip, self.manifest = build("1.1.0"), {"tag": "v1.1.0"}
        swap = "        exchange(staged, ROOT)\n"
        crash = release._REMOTE.replace(swap, swap + "        os._exit(1)\n")
        with mock.patch.object(release, "_REMOTE", crash), self.assertRaises(frame_android.FrameError):
            self.apply(self.check())
        pending, = self.home.glob(".frameplayerx.frame-update-*")
        self.assertEqual((pending / "VERSION").read_text(), "1.0.0\n")
        self.assertEqual((self.home / "frameplayerx.frame-control-backup/VERSION").read_text(), "1.0.0-beta.4\n")
        before = snapshot_tree(self.home)
        self.assertIn(pending.name, self.check()["message"])
        self.assertEqual(snapshot_tree(self.home), before)

    def test_package_file_cannot_replace_a_folder_of_saves(self):
        (self.folder / "saves").mkdir()
        (self.folder / "saves/slot1").write_text("mine")
        self.zip = build("1.0.0", {"saves": "defaults"})
        self.refuses("file|folder|conflict", lambda: self.apply(self.check()))

    def test_named_pipe_is_never_silently_omitted(self):
        pipe = self.folder / "player.fifo"
        os.mkfifo(pipe)
        before = snapshot_tree(self.home)
        try:
            self.apply(self.check())
        except (server.Failure, frame_android.FrameError) as error:
            self.assertRegex(str(error), "pipe|special|unsupported|file")
            self.assertEqual(snapshot_tree(self.home), before)
        else:
            self.assertEqual((self.folder / "VERSION").read_text(), "1.0.0\n")
        # snapshot_tree only records regular files and links.
        self.assertTrue(pipe.is_fifo())

    def test_private_saves_directory_keeps_its_mode_with_normal_remote_umask(self):
        saves = self.folder / "saves"
        saves.mkdir(mode=0o700)
        (saves / "slot1").write_text("mine")

        def ssh(cmd, **kwargs):
            return self.ssh("umask 022 && " + cmd, **kwargs)

        with mock.patch.object(frame_android, "ssh", side_effect=ssh):
            self.apply(self.check())
        self.assertEqual((self.folder / "VERSION").read_text(), "1.0.0\n")
        self.assertEqual((saves / "slot1").read_text(), "mine")
        self.assertEqual(stat.S_IMODE(saves.stat().st_mode), 0o700)

    def test_second_window_cannot_swap_while_first_publishes_backup(self):
        swap = "        exchange(staged, ROOT)\n"
        ready, resume = self.root / "ready", self.root / "resume"
        pause = (f"        import time\n        open({str(ready)!r}, 'w').close()\n"
                 f"        while not os.path.exists({str(resume)!r}): time.sleep(0.02)\n")
        first = self.check()
        with ThreadPoolExecutor(max_workers=1) as worker:
            try:
                with mock.patch.object(release, "_REMOTE", release._REMOTE.replace(swap, swap + pause)):
                    job = worker.submit(self.apply, first)
                    deadline = time.monotonic() + 15
                    while not ready.exists() and not job.done() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(ready.exists())
                self.zip, self.manifest = build("1.1.0"), {"tag": "v1.1.0"}
                self.refuses("already being updated", lambda: self.apply(self.check()))
            finally:
                resume.touch()
            job.result()
        self.assertEqual((self.home / "frameplayerx.frame-control-backup/VERSION").read_text(), "1.0.0-beta.4\n")

    def test_preserve_files_added_to_a_previous_backup(self):
        self.apply(self.check())
        (self.home / "frameplayerx.frame-control-backup/notes").write_text("mine")
        self.zip, self.manifest = build("1.1.0"), {"tag": "v1.1.0"}
        self.refuses("backup", lambda: self.apply(self.check()))

    def test_restricting_just_the_backup_root_prevents_rotation(self):
        self.folder.chmod(0o755)
        self.apply(self.check())
        backup = self.home / "frameplayerx.frame-control-backup"
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o755)
        live_inode, backup_inode = self.folder.stat().st_ino, backup.stat().st_ino
        backup.chmod(0o700)
        self.zip, self.manifest = build("1.1.0"), {"tag": "v1.1.0"}
        with self.subTest("refuse to rotate a modified backup"):
            self.refuses("backup", lambda: self.apply(self.check()))
        self.assertEqual((backup.stat().st_ino, stat.S_IMODE(backup.stat().st_mode)), (backup_inode, 0o700))
        self.assertEqual((self.folder.stat().st_ino, stat.S_IMODE(self.folder.stat().st_mode)), (live_inode, 0o755))

    def test_package_folder_cannot_replace_a_user_file(self):
        (self.folder / "prefs").write_text("mine")
        self.zip = build("1.0.0", {"prefs/default": "defaults"})
        self.refuses("file|folder|conflict", lambda: self.apply(self.check()))

    def test_in_place_upgrade_after_check_invalidates_the_offer(self):
        self.install(build("1.0.0"))
        self.zip, self.manifest = build("2.0.0"), {"tag": "v2.0.0"}
        found = self.check()
        self.install(build("3.0.0"))
        self.refuses("changed|newer|check again", lambda: self.apply(found))

    def test_launcher_changed_in_place_even_with_unchanged_version(self):
        found = self.check()
        launcher = self.folder / "frameplayerx.sh"
        launcher.write_text("#!/bin/sh\necho local build")
        self.refuses("changed|check again", lambda: self.apply(found))

    def test_known_version_needs_a_comparable_offer(self):
        self.install(build("2.0.0"))
        self.manifest = {"file": {"url": "https://apps.example.org/latest/app.zip"}}
        try:
            found = self.check()
        except server.Failure as error:
            self.assertRegex(str(error), "version")
        else:
            self.assertNotIn("token", found)
        self.download.assert_not_called()

    def test_hashed_package_is_older_than_both_install_and_offer(self):
        self.install(build("2.0.0"))
        self.manifest = {"top": {"version": "3.0.0"}, "tag": "v3.0.0"}
        self.zip = build("1.0.0")
        found = self.check()
        self.assertEqual(found["available"], "3.0.0")
        self.refuses("version|older", lambda: self.apply(found))

    def test_missing_package_version_cannot_reuse_the_installed_marker(self):
        self.zip = build("1.0.0", {"VERSION": None})
        found = self.check()
        self.refuses("version|VERSION", lambda: self.apply(found))

    def test_never_offers_an_older_version(self):
        (self.folder / "VERSION").write_text("1.1.0-beta.4")
        found = self.check()
        self.assertNotIn("token", found)
        self.assertIn("newer than the publisher's latest release", found["message"])

    def test_installed_version_with_bom_blocks_downgrade(self):
        (self.folder / "VERSION").write_bytes(b"\xef\xbb\xbf3.0.0\n")
        found = self.check()
        self.assertNotIn("token", found)
        self.assertEqual(found["current"], "3.0.0")

    def test_bom_in_matching_package_version_is_accepted(self):
        self.zip = build("1.0.0", {"VERSION": b"\xef\xbb\xbf1.0.0\n"})
        self.apply(self.check())
        self.assertEqual(self.check()["current"], "1.0.0")

    def test_invalid_version_marker_is_not_a_missing_marker(self):
        for marker in (b"", b"nightly", b"\xff\xfe"):
            with self.subTest(marker=marker):
                (self.folder / "VERSION").write_bytes(marker)
                self.refuses("version|VERSION", self.check)

    def test_unversioned_payload_changed_behind_stable_wrapper(self):
        (self.folder / "VERSION").unlink()
        found = self.check()
        (self.folder / "frameplayerx").write_text("newer local build")
        self.refuses("changed", lambda: self.apply(found))

    def test_unknown_installed_version_says_so_and_same_files_change_nothing(self):
        (self.folder / "VERSION").unlink()
        # extractall() doesn't restore the executable bits supplied by build().
        for name in ("frameplayerx.sh", "frameplayerx"):
            (self.folder / name).chmod(0o755)
        self.assertIsNone(self.check()["current"])
        self.zip = build("1.0.0-beta.4", {"VERSION": None})
        found = self.check()
        before = snapshot_tree(self.home)
        self.assertIn("Nothing changed", self.apply(found)["message"])
        self.assertEqual(before, snapshot_tree(self.home))

    def test_unversioned_update_repairs_only_helper_execute_permission(self):
        self.import_moon()
        (self.folder / "VERSION").unlink()
        launcher, helper = self.folder / "run.sh", self.folder / "helper"
        launcher.write_text('#!/bin/sh\ncd "$(dirname "$0")"\n'
                            'if test -x ./helper; then exec ./helper; fi\necho "export unavailable"\n')
        launcher.chmod(0o755)
        helper.write_text("#!/bin/sh\necho 'export ready'\n")
        helper.chmod(0o644)
        self.assertEqual(subprocess.check_output([str(launcher)], cwd=self.home), b"export unavailable\n")
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            for path in (launcher, helper):
                info = zipfile.ZipInfo("Moon/" + path.name)
                info.external_attr = (stat.S_IFREG | 0o755) << 16
                z.writestr(info, path.read_bytes())
        self.zip = out.getvalue()
        before = snapshot_tree(self.folder)
        result = self.apply(self.check(link=OTHER))
        self.assertEqual(snapshot_tree(self.folder), before)
        self.assertEqual(subprocess.check_output([str(launcher)], cwd=self.home), b"export ready\n")
        self.assertIn("Updated Moon", result["message"])
        self.assertEqual(stat.S_IMODE((self.home / "Moon.frame-control-backup/helper").stat().st_mode), 0o644)
        inode = self.folder.stat().st_ino
        self.assertIn("Nothing changed", self.apply(self.check())["message"])
        self.assertEqual(self.folder.stat().st_ino, inode)

    def test_pasted_link_is_checked_then_remembered(self):
        moved = self.home / "Apps/moon"
        moved.parent.mkdir(exist_ok=True)
        self.folder.rename(moved)
        (moved / "frameplayerx.sh").rename(moved / "moon.sh")
        self.shortcut(moved / "moon.sh", "Moon", 3200000302)
        self.item = self.import_app("Moon")
        self.zip = build("1.0.0", top="moon/", exe="moon.sh")
        self.manifest = {"file": {"exe": "moon/moon.sh"}, "top": {"name": "Moon", "version": "1.0.0"}}
        listed = lambda: next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == self.item)
        self.refuses("Paste the app's install link", self.check)
        self.manifest["file"]["exe"] = "moon/other.sh"
        self.refuses("different app", lambda: self.check(link=OTHER))
        self.assertEqual(listed()["update"], {"link": "", "builtin": False})
        self.manifest["file"]["exe"] = "moon/moon.sh"
        self.check(link="frame-control://install?manifest=" + OTHER.replace(":", "%3A").replace("/", "%2F"))
        self.assertEqual(listed()["update"], {"link": OTHER, "builtin": False})
        self.assertEqual(self.check()["available"], "1.0.0")
        self.fetched.assert_called_with(OTHER, False)

    def test_manifest_must_name_a_zip_its_hash_and_the_program(self):
        for change in ({"sha256": None}, {"exe": None}, {"url": "https://apps.example.org/app.apk"}):
            self.manifest = {"file": change}
            self.refuses("can't be used for updates", self.check)

    def moon_player(self, installed, packaged):
        apps = self.home / "Apps"
        # Leave just Heroic next to moon so the shared-folder heuristic permits the swap.
        (apps / "LocalTool").rename(self.root / "LocalTool")
        self.folder = apps / "moon"
        self.install(build(installed, {"frameplayerx": None}, top="Apps/moon/", exe="moon.sh"))
        self.shortcut(self.folder / "moon.sh", "Moon Player", 3200000302)
        self.item = self.import_app("Moon Player")
        self.manifest = {"top": {"name": "Moon Player"}, "file": {"exe": "moon/moon.sh"}, "tag": "v2.0.0"}
        self.zip = build(packaged, {"frameplayerx": None}, top="moon/", exe="moon.sh")

    def test_display_name_different_from_wrapper_never_swaps_the_parent(self):
        self.moon_player("3.0.0", "2.0.0")
        apps = self.folder.parent
        before = snapshot_tree(self.home)
        inodes = (apps.stat().st_ino, (apps / "Heroic").stat().st_ino)
        try:
            found = self.check(link=OTHER)
        except server.Failure as error:
            self.assertRegex(str(error), "folder|layout|version|different app")
        else:
            if "token" in found:
                self.apply(found)
            with self.subTest("checked version"):
                self.assertEqual(found["current"], "3.0.0")
                self.assertNotIn("token", found)
        with self.subTest("exchange boundary"):
            self.assertEqual((apps.stat().st_ino, (apps / "Heroic").stat().st_ino), inodes)
            self.assertFalse((self.home / "Apps.frame-control-backup").exists())
        self.assertEqual(snapshot_tree(self.home), before)
        self.download.assert_not_called()

    def test_nested_package_version_must_match_the_offer(self):
        self.moon_player("1.0.0", "0.9.0")
        self.refuses("folder|layout|version|different app", lambda: self.apply(self.check(link=OTHER)))
        self.assertFalse((self.home / "Apps.frame-control-backup").exists())

    def test_unmarked_nested_folder_cannot_authorize_parent_exchange(self):
        self.moon_player("1.0.0", "2.0.0")
        (self.folder / "VERSION").unlink()
        self.refuses("folder", lambda: self.check(link=OTHER))
        self.download.assert_not_called()

    def test_nested_version_only_in_download_is_refused_before_swap(self):
        self.import_moon("bin/run.sh")
        self.zip = build("2.0.0", {"frameplayerx": None, "bin/VERSION": "0.9.0"}, top="", exe="bin/run.sh")
        self.manifest["file"]["exe"] = "bin/run.sh"
        found = self.check(link=OTHER)
        self.assertEqual(found["folder"], "~/Moon")
        self.refuses("different folder", lambda: self.apply(found))

    def import_moon(self, exe="run.sh"):
        self.folder = self.home / "Moon"
        self.install(build("1.0.0", {"frameplayerx": None}, top="Moon/", exe=exe))
        self.shortcut(self.folder / exe, "Moon", 3200000302)
        self.item = self.import_app("Moon")
        self.zip = build("2.0.0", {"frameplayerx": None}, top="Moon/", exe=exe)
        self.manifest = {"top": {"name": "Moon"}, "file": {"exe": "Moon/" + exe}, "tag": "v2.0.0"}

    def moon_with_shared_save(self, *, symbolic=False):
        self.import_moon()
        launcher = self.folder / "run.sh"
        launcher.write_text('#!/bin/sh\ncd "$(dirname "$0")" || exit 1\ncat save.txt\n')
        launcher.chmod(0o755)
        shared = self.home / "Saves/Moon.txt"
        shared.parent.mkdir()
        shared.write_text("synced game 1\n")
        save = self.folder / "save.txt"
        if symbolic:
            save.symlink_to(shared)
        else:
            os.link(shared, save)
        self.assertEqual(subprocess.check_output([str(launcher)], cwd=self.home), b"synced game 1\n")
        self.zip = build("2.0.0", {"frameplayerx": None, "run.sh": launcher.read_text()}, top="Moon/", exe="run.sh")
        return shared, save, launcher

    def assert_save_still_shared(self, shared, save, launcher):
        shared.write_text("synced game 2\n")
        with self.subTest("sync to app"):
            self.assertEqual(subprocess.check_output([str(launcher)], cwd=self.home), b"synced game 2\n")
        save.write_text("local game 3\n")
        self.assertEqual(shared.read_text(), "local game 3\n")
        self.assertTrue(shared.samefile(save))

    def test_external_hard_link_refuses_update_before_detaching_save(self):
        shared, save, launcher = self.moon_with_shared_save()
        inode = self.folder.stat().st_ino
        with self.subTest("refuse before exchange"):
            self.refuses("hard.link|shared file|linked", lambda: self.apply(self.check(link=OTHER)))
        with self.subTest("no replacement or backup"):
            self.assertEqual(self.folder.stat().st_ino, inode)
            self.assertFalse((self.home / "Moon.frame-control-backup").exists())
            self.assertFalse(list(self.home.glob(".Moon.frame-update-*")))
        self.assert_save_still_shared(shared, save, launcher)

    def test_external_symbolic_save_link_survives_update(self):
        shared, save, launcher = self.moon_with_shared_save(symbolic=True)
        self.apply(self.check(link=OTHER))
        self.assertEqual((self.folder / "VERSION").read_text(), "2.0.0\n")
        self.assertTrue(save.is_symlink())
        self.assert_save_still_shared(shared, save, launcher)

    def test_internal_save_links_survive_rotation_without_sharing_the_backup(self):
        self.import_moon()
        save, alias = self.folder / "save.txt", self.folder / "lib/slot"
        save.write_text("original")
        save.chmod(0o600)
        os.link(save, alias)
        backup = self.home / "Moon.frame-control-backup"
        for version in ("2.0.0", "3.0.0"):
            previous = save.read_text()
            self.apply(self.moon_release(version))
            self.assertTrue(save.samefile(alias))
            self.assertTrue((backup / "save.txt").samefile(backup / "lib/slot"))
            self.assertFalse(save.samefile(backup / "save.txt"))
            self.assertEqual(stat.S_IMODE(alias.stat().st_mode), 0o600)
            alias.write_text(version)
            self.assertEqual(save.read_text(), version)
            self.assertEqual((backup / "save.txt").read_text(), previous)

    def test_zip_replacing_one_name_of_a_linked_save_is_refused(self):
        self.import_moon()
        save, alias = self.folder / "save.txt", self.folder / "lib/slot"
        save.write_text("mine")
        os.link(save, alias)
        self.zip = build("2.0.0", {"frameplayerx": None, "lib/slot": "defaults"}, top="Moon/", exe="run.sh")
        self.refuses("hard.link|shared file|linked", lambda: self.apply(self.check(link=OTHER)))
        self.assertTrue(save.samefile(alias))
        self.assertEqual(alias.read_text(), "mine")

    def test_failure_to_recreate_internal_save_link_stops_before_swap(self):
        self.import_moon()
        save, alias = self.folder / "save.txt", self.folder / "lib/slot"
        save.write_text("mine")
        os.link(save, alias)
        inode = self.folder.stat().st_ino
        denied = ('import os\ndef deny_link(*args, **kwargs): raise OSError(95, "Operation not supported")\n'
                  'os.link = deny_link\n')
        found = self.check(link=OTHER)
        with mock.patch.object(release, "_REMOTE", denied + release._REMOTE):
            self.refuses("link|not supported", lambda: self.apply(found))
        self.assertEqual(self.folder.stat().st_ino, inode)
        self.assertTrue(save.samefile(alias))
        self.assertFalse((self.home / "Moon.frame-control-backup").exists())
        self.assertFalse(list(self.home.glob(".Moon.frame-update-*")))

    def moon_with_output_directory(self):
        self.import_moon()
        old = self.folder / "run.sh"
        old.chmod(0o755)
        self.assertEqual(subprocess.check_output([str(old)], cwd=self.home), b"1.0.0\n")
        script = '#!/bin/sh\nset -e\ncd "$(dirname "$0")"\necho started >output/result\necho 2.0.0\n'
        data = build("2.0.0", {"frameplayerx": None, "lib/libavcodec.so": None, "run.sh": script},
                     top="Moon/", exe="run.sh")
        self.zip = with_directories(data, "Moon", "Moon/output")

    def test_update_keeps_explicit_empty_directory_required_by_launcher(self):
        self.moon_with_output_directory()
        clean = self.root / "clean"
        with zipfile.ZipFile(io.BytesIO(self.zip)) as z:
            z.extractall(clean)
        (clean / "Moon/run.sh").chmod(0o755)
        self.assertEqual(subprocess.check_output([str(clean / "Moon/run.sh")], cwd=clean), b"2.0.0\n")
        self.assertEqual((clean / "Moon/output/result").read_text(), "started\n")

        self.apply(self.check(link=OTHER))
        backup = self.home / "Moon.frame-control-backup"
        self.assertEqual(subprocess.check_output([str(backup / "run.sh")], cwd=self.home), b"1.0.0\n")
        with self.subTest("empty before first launch"):
            self.assertEqual(list((self.folder / "output").iterdir()), [])
        self.assertEqual(subprocess.check_output([str(self.folder / "run.sh")], cwd=self.home), b"2.0.0\n")
        self.assertEqual((self.folder / "output/result").read_text(), "started\n")

    def test_explicit_empty_directory_conflicting_with_user_file_stops_update(self):
        self.moon_with_output_directory()
        output = self.folder / "output"
        output.write_text("mine")
        inode = self.folder.stat().st_ino
        with self.subTest("refuse the conflict"):
            self.refuses("file|folder|conflict", lambda: self.apply(self.check(link=OTHER)))
        self.assertEqual(output.read_text(), "mine")
        self.assertEqual(self.folder.stat().st_ino, inode)
        self.assertFalse((self.home / "Moon.frame-control-backup").exists())

    def test_explicit_directory_keeps_existing_private_mode_and_files(self):
        self.moon_with_output_directory()
        output = self.folder / "output"
        output.mkdir(mode=0o700)
        (output / "saved").write_text("mine")
        self.apply(self.check(link=OTHER))
        self.assertEqual((self.folder / "VERSION").read_text(), "2.0.0\n")
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o700)
        self.assertEqual((output / "saved").read_text(), "mine")

    def test_reapply_after_rollback_preserves_restricted_directory(self):
        self.moon_with_output_directory()
        private = self.folder / "lib"
        private.chmod(0o500)
        backup = self.home / "Moon.frame-control-backup"
        for attempt in range(2):
            if attempt:
                self.folder.rename(self.home / "rolled-aside")
                backup.rename(self.folder)
            self.assertEqual(subprocess.check_output([str(self.folder / "run.sh")], cwd=self.home), b"1.0.0\n")
            self.apply(self.check(link=OTHER))
            self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o500)
            self.assertEqual(stat.S_IMODE((backup / "lib").stat().st_mode), 0o500)
            self.assertEqual((private / "libavcodec.so").read_text(), "codec 1.0.0")
            self.assertEqual(subprocess.check_output([str(self.folder / "run.sh")], cwd=self.home), b"2.0.0\n")

    def test_unreadable_directory_is_not_replaced_by_empty_directory(self):
        self.moon_with_output_directory()
        output = self.folder / "output"
        output.mkdir()
        (output / "saved").write_text("mine")
        inode = output.stat().st_ino
        output.chmod(0o000)
        try:
            if os.access(output, os.R_OK):
                self.skipTest("requires a user without read access")
            with self.assertRaises(server.Failure):
                self.check(link=OTHER)
            self.download.assert_not_called()
            self.assertEqual(output.stat().st_ino, inode)
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0)
        finally:
            output.chmod(0o700)
        self.assertEqual((output / "saved").read_text(), "mine")

    def test_explicit_directory_cannot_have_a_file_as_its_parent(self):
        self.import_moon()
        self.zip = with_directories(self.zip, "Moon/run.sh/empty")
        self.refuses("file|folder|conflict", lambda: self.apply(self.check(link=OTHER)))

    def test_unwrapped_empty_directory_cannot_follow_an_installed_link(self):
        self.import_moon("bin/run.sh")
        outside = self.home / "other"
        outside.mkdir()
        (self.folder / "output").symlink_to(outside, target_is_directory=True)
        self.manifest["file"]["exe"] = "bin/run.sh"
        data = build("2.0.0", {"frameplayerx": None}, top="", exe="bin/run.sh")
        self.zip = with_directories(data, "bin", "output/empty")
        self.refuses("file|folder|link", lambda: self.apply(self.check(link=OTHER)))
        self.assertEqual(list(outside.iterdir()), [])

    def test_identical_files_need_update_only_when_explicit_directory_is_missing(self):
        self.import_moon()
        (self.folder / "VERSION").unlink()
        (self.folder / "run.sh").chmod(0o755)
        data = build("1.0.0", {"frameplayerx": None, "VERSION": None}, top="Moon/", exe="run.sh")
        self.zip = with_directories(data, "Moon/output/empty")
        before = snapshot_tree(self.folder)
        self.apply(self.check(link=OTHER))
        self.assertTrue((self.folder / "output/empty").is_dir())
        self.assertEqual(snapshot_tree(self.folder), before)
        inode = self.folder.stat().st_ino
        self.assertIn("Nothing changed", self.apply(self.check())["message"])
        self.assertEqual(self.folder.stat().st_ino, inode)

    def test_generic_script_name_cannot_authorize_a_different_app(self):
        self.import_moon()
        self.zip = build("2.0.0", {"frameplayerx": None}, top="Sun/", exe="run.sh")
        self.manifest = {"top": {"name": "Sun"}, "file": {"exe": "Sun/run.sh"}, "tag": "v2.0.0"}
        self.refuses("different app|match|Sun", lambda: self.check(link="https://apps.example.org/sun/install.json"))
        items = server.imported_action({"action": "refresh"})["items"]
        self.assertEqual(next(x for x in items if x["id"] == self.item)["update"]["link"], "")
        self.download.assert_not_called()

    def test_archive_must_match_the_publishers_launcher_path(self):
        self.import_moon()
        self.zip = build("2.0.0", {"frameplayerx": None}, top="Sun/", exe="run.sh")
        found = self.check(link=OTHER)
        self.refuses("laid out differently|different app", lambda: self.apply(found))

    def test_another_window_changed_the_publisher(self):
        self.import_moon()
        old = self.check(link=OTHER)
        self.check(link="https://apps.example.org/moon/new.json")
        self.refuses("changed", lambda: self.apply(old))
        self.download.assert_not_called()

    def test_slow_check_cannot_overwrite_a_later_publisher_choice(self):
        self.import_moon()
        newer = "https://apps.example.org/moon/new.json"
        checked = {}

        def fetch(url, allow_local):
            if url == OTHER:
                checked.update(self.check(link=newer))
            return self.fetch(url, allow_local)

        self.fetched.side_effect = fetch
        self.refuses("changed", lambda: self.check(link=OTHER))
        self.assertEqual(self.check()["source"], newer)
        self.apply(checked)

    def test_slow_check_cannot_attach_its_link_to_a_new_reference(self):
        self.import_moon()

        def fetch(url, allow_local):
            server.imported_action({"action": "remove", "id": self.item})
            self.assertEqual(self.import_app("Moon"), self.item)
            return self.fetch(url, allow_local)

        self.fetched.side_effect = fetch
        self.refuses("changed", lambda: self.check(link=OTHER))
        self.refuses("Paste", self.check)

    def moon_details(self):
        rows = server.imported_action({"action": "refresh"})["items"]
        return next(x for x in rows if x["id"] == self.item)

    def test_list_correlates_a_lost_check_with_only_its_own_save_in_memory(self):
        self.import_moon()
        request_id = "a1" * 16
        original = self.revision
        self.check(link=OTHER, update_request_id=request_id)
        # Ignore the Check reply, as if it never reached the page.
        row = self.moon_details()
        self.assertEqual(row.get("update_request_id"), request_id)
        self.assertNotIn(row["update_revision"], (original, request_id))
        self.assertNotIn(request_id, frame_existing._store_path().read_text())
        self.assertNotIn("token", row)
        self.assertEqual(row["update"]["link"], OTHER)
        self.refuses("expired", lambda: release.take(request_id, self.item, self.headset))

        # Reading the same source doesn't claim another window's save.
        self.check(link=OTHER, update_request_id="b2" * 16)
        again = self.moon_details()
        self.assertEqual(again["update_revision"], row["update_revision"])
        self.assertEqual(again.get("update_request_id"), request_id)
        self.check(link="https://apps.example.org/moon/new.json", update_request_id="c3" * 16)
        changed = self.moon_details()
        self.assertNotEqual(changed["update_revision"], row["update_revision"])
        self.assertEqual(changed.get("update_request_id"), "c3" * 16)
        frame_existing.clear_scans()
        self.assertIsNone(self.moon_details().get("update_request_id"))

    def test_invalid_check_request_id_is_rejected_before_contacting_the_publisher(self):
        self.import_moon()
        for bad in ([], "a" * 33, "not-an-id"):
            self.refuses("request ID", lambda: self.check(link=OTHER, update_request_id=bad))
        self.fetched.assert_not_called()

    def test_same_id_reimport_does_not_inherit_a_check_receipt_or_bypass_stale_revision(self):
        self.import_moon()
        request_id = "d4" * 16
        self.check(link=OTHER, update_request_id=request_id)
        old = self.revision
        server.imported_action({"action": "remove", "id": self.item})
        self.assertEqual(self.import_app("Moon"), self.item)
        self.check(link=OTHER)
        row = self.moon_details()
        self.assertNotEqual(row["update_revision"], old)
        self.assertIsNone(row.get("update_request_id"))
        self.fetched.reset_mock()
        self.refuses("changed", lambda: self.check(link=OTHER, update_revision=old, update_request_id=request_id))
        self.fetched.assert_not_called()

    def check_during_first_probe(self, other_window):
        displayed = self.moon_details()["update_revision"]
        probe = frame_existing.probe_frame

        def paused():
            result = probe()
            # Complete the other window's request before A reads the saved items.
            first.side_effect = probe
            other_window(displayed)
            return result

        with mock.patch.object(frame_existing, "probe_frame", side_effect=paused) as first:
            with self.subTest("stale check"):
                self.refuses("changed|refresh|Refresh", lambda: self.check(link=OTHER, update_revision=displayed))
            first.assert_called()

    def test_publisher_changed_while_first_probe_was_in_flight(self):
        self.import_moon()
        newer = "https://apps.example.org/moon/new.json"
        checked = {}

        def choose(revision):
            checked.update(self.check(link=newer, update_revision=revision))

        self.check_during_first_probe(choose)
        self.assertEqual(self.moon_details()["update"]["link"], newer)
        self.fetched.assert_called_once_with(newer, False)
        self.apply(checked)
        self.assertEqual((self.folder / "VERSION").read_text(), "2.0.0\n")

    def test_reimport_while_first_probe_was_in_flight(self):
        self.import_moon()

        def reimport(revision):
            server.imported_action({"action": "remove", "id": self.item})
            self.assertEqual(self.import_app("Moon"), self.item)
            self.assertNotEqual(self.moon_details()["update_revision"], revision)

        self.check_during_first_probe(reimport)
        self.assertEqual(self.moon_details()["update"]["link"], "")
        self.fetched.assert_not_called()

    def test_stale_details_cannot_restore_a_previously_submitted_source(self):
        self.import_moon()
        self.check(link=OTHER)
        displayed = self.moon_details()["update_revision"]
        newer = "https://apps.example.org/moon/new.json"
        self.check(link=newer, update_revision=displayed)
        self.fetched.reset_mock()
        self.refuses("changed|refresh|Refresh", lambda: self.check(link=OTHER, update_revision=displayed))
        self.fetched.assert_not_called()
        self.assertEqual(self.moon_details()["update"]["link"], newer)

    def test_omitted_revision_cannot_bypass_a_new_reference(self):
        self.import_moon()
        self.refuses("changed", lambda: server.imported_action({
            "action": "check-release", "id": self.item, "headset_id": self.headset, "link": OTHER}))
        self.fetched.assert_not_called()

    def test_legacy_import_can_save_its_first_publisher(self):
        self.import_moon()
        store = frame_existing._load_store()
        key = frame_existing.target_key_for(headset_id=self.headset)
        row = next(x for x in store["targets"][key]["items"] if x["id"] == self.item)
        del row["update_revision"]
        frame_existing._save_store(store)
        self.revision = None
        found = self.check(link=OTHER)
        self.assertTrue(found["update_revision"])
        self.assertEqual(found["update_revision"], self.moon_details()["update_revision"])
        self.apply(found)
        self.assertEqual(self.check()["current"], "2.0.0")

    def test_source_changed_while_copying(self):
        self.import_moon()
        found = self.check(link=OTHER)

        def switch(src, dest):
            self.copy(src, dest)
            self.check(link="https://apps.example.org/moon/new.json")

        with mock.patch.object(frame_android, "_copy", side_effect=switch):
            self.refuses("changed", lambda: self.apply(found))

    def test_same_app_reimported_with_same_publisher_requires_new_consent(self):
        self.import_moon()
        found = self.check(link=OTHER)
        server.imported_action({"action": "remove", "id": self.item})
        self.assertEqual(self.import_app("Moon"), self.item)
        self.check(link=OTHER)
        self.refuses("changed", lambda: self.apply(found))
        self.download.assert_not_called()

    def test_reference_cannot_be_changed_during_publication(self):
        self.import_moon()
        found = self.check(link=OTHER)
        remote = release._remote
        newer = "https://apps.example.org/moon/new.json"

        def publish(app, archive=None, *args, **kwargs):
            if archive:
                self.refuses("being updated", lambda: self.check(link=newer))
                self.refuses("being updated", lambda: server.imported_action({"action": "remove", "id": self.item}))
            return remote(app, archive, *args, **kwargs)

        with mock.patch.object(release, "_remote", side_effect=publish):
            self.apply(found)
        self.check(link=newer)
        self.assertEqual(self.check()["current"], "2.0.0")
        self.fetched.assert_called_with(newer, False)

    def test_cleared_link_does_not_contact_the_saved_publisher(self):
        self.import_moon()
        self.check(link=OTHER)
        self.check()
        self.fetched.assert_called_with(OTHER, False)
        self.fetched.reset_mock()
        self.refuses("link", lambda: self.check(link=""))
        self.fetched.assert_not_called()

    def test_offer_identifies_the_manifest_and_download_for_confirmation(self):
        self.import_moon()
        found = self.check(link=OTHER)
        self.assertEqual((found.get("source"), found.get("file")), (OTHER, "app-aarch64.zip"))

    def test_unwrapped_relative_launcher_updates_the_confirmed_app_root(self):
        self.import_moon("bin/run.sh")
        self.zip = build("2.0.0", {"frameplayerx": None}, top="", exe="bin/run.sh")
        self.manifest["file"]["exe"] = "bin/run.sh"
        found = self.check(link=OTHER)
        self.assertEqual((found["folder"], found["current"]), ("~/Moon", "1.0.0"))
        self.apply(found)
        self.assertEqual((self.folder / "VERSION").read_text(), "2.0.0\n")
        self.assertIn("2.0.0", (self.folder / "bin/run.sh").read_text())
        self.assertEqual((self.folder / "lib/libavcodec.so").read_text(), "codec 2.0.0")

    def import_relative_moon(self):
        self.import_moon()
        server.imported_action({"action": "remove", "id": self.item})
        (self.folder / "run.sh").chmod(0o755)
        row = {"appid": 3200000302, "name": "Moon", "exe": '"./run.sh"',
               "start_dir": f'"{self.folder}"', "launch_options": '--profile "Living Room"'}
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([row]))
        self.assertEqual(self.import_app("Moon"), self.item)
        item = self.moon_details()
        self.assertEqual(item["status"], "ready")
        self.assertTrue(item["launch_supported"])
        self.assertEqual(item["launcher"]["target"], "~/Moon/run.sh")
        return row

    def test_relative_steam_exe_uses_quoted_start_dir_for_check_and_apply(self):
        self.import_relative_moon()
        original = self.hs["acct1_vdf"].read_bytes()
        self.assertEqual(subprocess.check_output(["./run.sh"], cwd=self.folder), b"1.0.0\n")
        found = self.check(link=OTHER)
        self.assertEqual((found["folder"], found["current"]), ("~/Moon", "1.0.0"))
        self.assertEqual(self.moon_details()["update"]["link"], OTHER)
        self.apply(self.check())
        self.assertEqual(subprocess.check_output(["./run.sh"], cwd=self.folder), b"2.0.0\n")
        self.assertEqual(self.hs["acct1_vdf"].read_bytes(), original)

    def test_relative_launcher_keeps_original_shortcut_fields_in_the_offer(self):
        row = self.import_relative_moon()
        alias = self.home / "Moon Alias"
        alias.symlink_to(self.folder)
        for change in ({"start_dir": f'"{alias}"'}, {"launch_options": "--other"}):
            with self.subTest(change=change):
                self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([row]))
                found = self.check(link=OTHER)
                self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([{**row, **change}]))
                self.refuses("changed", lambda: self.apply(found))
        self.download.assert_not_called()

    def test_relative_exe_cannot_follow_a_different_live_start_dir_during_copy(self):
        row = self.import_relative_moon()
        other = self.home / "Other"
        shutil.copytree(self.folder, other)
        self.cef_shortcuts = [dict(row)]
        found = self.check(link=OTHER)

        def redirect(src, dest):
            self.copy(src, dest)
            self.cef_shortcuts[0]["start_dir"] = f'"{other}"'

        with mock.patch.object(frame_android, "_copy", side_effect=redirect):
            self.refuses("changed", lambda: self.apply(found))

    def test_relative_exe_does_not_authorize_apply_on_a_different_device(self):
        self.import_relative_moon()
        found = self.check(link=OTHER)
        self.device = "unit-b"
        self.refuses("not registered|changed", lambda: self.apply(found))
        self.download.assert_not_called()

    def test_nested_launcher_cannot_bypass_the_app_version(self):
        self.import_moon("bin/run.sh")
        (self.folder / "VERSION").write_text("3.0.0")
        self.zip = build("2.0.0", {"frameplayerx": None}, top="", exe="run.sh")
        self.manifest["file"]["exe"] = "run.sh"
        self.refuses("folder|layout|version", lambda: self.check(link=OTHER))

    def test_running_launcher_handed_off_to_another_script(self):
        self.assert_running_handoff_refused("Moon")

    def test_running_script_through_a_directory_alias(self):
        (self.home / "MoonLink").symlink_to("Moon", target_is_directory=True)
        self.assert_running_handoff_refused("MoonLink")

    def test_relative_script_still_open_after_chdir_without_an_open_save(self):
        self.import_moon()
        script = self.folder / "run.sh"
        script.write_text('#!/bin/sh\ncd "$HOME" || exit 1\necho ready\nread -r line\n')
        found = self.check(link=OTHER)
        with subprocess.Popen(["/bin/sh", "./run.sh"], cwd=self.folder, env={"HOME": str(self.home)},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as app:
            self.assertEqual(app.stdout.readline(), b"ready\n")
            proc = Path("/proc") / str(app.pid)
            self.assertEqual((proc / "cwd").resolve(), self.home)
            self.assertIn(script, [fd.resolve() for fd in (proc / "fd").iterdir()])
            self.refuses("running", lambda: self.apply(found))

    def test_open_save_writer_blocks_swap_but_similarly_named_sibling_does_not(self):
        self.import_moon()
        save = self.folder / "save.txt"
        save.write_text("initial\n")
        found = self.check(link=OTHER)
        with save.open("a") as writer:
            self.refuses("running|open|use", lambda: self.apply(found))
            writer.write("new save\n")
        sibling = self.home / "Moon-other"
        sibling.mkdir()
        sibling_fd = os.open(sibling, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, sibling_fd)
        with (sibling / "save.txt").open("w"), save.open("r"):
            self.apply(self.check())
        self.assertEqual((self.folder / "VERSION").read_text(), "2.0.0\n")
        self.assertEqual(save.read_text(), "initial\nnew save\n")

    def test_script_that_changed_cwd_keeps_writing_to_live_save(self):
        self.assert_live_save_after_chdir(after_staging=False)

    def test_script_started_after_staging_keeps_writing_to_live_save(self):
        self.assert_live_save_after_chdir(after_staging=True)

    def test_open_app_directory_can_reopen_save_after_chdir(self):
        self.assert_live_save_after_chdir(after_staging=False, directory=".")

    def test_open_app_directory_after_staging_blocks_swap(self):
        self.assert_live_save_after_chdir(after_staging=True, directory=".")

    def test_open_subdirectory_can_reopen_save_after_chdir(self):
        self.assert_live_save_after_chdir(after_staging=False, directory="lib")

    def test_open_subdirectory_after_staging_blocks_swap(self):
        self.assert_live_save_after_chdir(after_staging=True, directory="lib")

    @unittest.skipUnless(sys.version_info >= (3, 13), "mmap trackfd=False")
    def test_shared_mapping_keeps_writing_to_live_save_after_fd_close(self):
        self.assert_live_save_after_chdir(after_staging=False, mapped=True)

    @unittest.skipUnless(sys.version_info >= (3, 13), "mmap trackfd=False")
    def test_shared_mapping_created_after_staging_blocks_swap(self):
        self.assert_live_save_after_chdir(after_staging=True, mapped=True)

    @unittest.skipUnless(sys.version_info >= (3, 13), "mmap trackfd=False")
    def test_read_only_and_private_mappings_allow_update(self):
        self.import_moon()
        save = self.folder / "save.txt"
        save.write_bytes(b"initial\n")
        sibling = self.home / "Moon-other"
        sibling.mkdir()
        other = sibling / "save.txt"
        other.write_bytes(b"initial\n")
        with save.open("r+b") as f, other.open("r+b") as g:
            readonly = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ, trackfd=False)
            private = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_COPY, trackfd=False)
            unrelated = mmap.mmap(g.fileno(), 0, access=mmap.ACCESS_WRITE, trackfd=False)
        with readonly, private, unrelated:
            self.apply(self.check(link=OTHER))
            private[:] = b"private\n"
            unrelated[:] = b"sibling\n"
            self.assertEqual(readonly[:], b"initial\n")
        self.assertEqual(save.read_bytes(), b"initial\n")
        self.assertEqual(other.read_bytes(), b"sibling\n")
        self.assertEqual((self.folder / "VERSION").read_text(), "2.0.0\n")

    def assert_live_save_after_chdir(self, *, after_staging, mapped=False, directory=None):
        self.import_moon()
        launcher = self.folder / "run.sh"
        command = 'exec "$PYTHON" -B ./main.py' if mapped or directory else "exec /bin/sh ./main.sh"
        launcher.write_text('#!/bin/sh\ncd "$(dirname "$0")" || exit 1\n' + command + '\n')
        launcher.chmod(0o755)
        save = self.folder / (directory or ".") / "save.txt"
        save.write_text("initial\n")
        if directory:
            (self.folder / "main.py").write_text(
                f'import os\nd = os.open({directory!r}, os.O_RDONLY | os.O_DIRECTORY)\n'
                'os.chdir(os.environ["HOME"])\nprint(d, flush=True)\ninput()\n'
                'fd = os.open("save.txt", os.O_WRONLY | os.O_APPEND, dir_fd=d)\n'
                'os.write(fd, b"latest\\n")\nos.close(fd)\nos.close(d)\n')
            replacement = {"main.py": "print('new')\n"}
        elif mapped:
            (self.folder / "main.py").write_text(
                'import mmap, os\nwith open("save.txt", "r+b") as f:\n'
                '    data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_WRITE, trackfd=False)\n'
                'os.chdir(os.environ["HOME"])\nprint("ready", flush=True)\ninput()\n'
                'data[:] = b"save v2\\n"\ndata.flush()\ndata.close()\n')
            replacement = {"main.py": "print('new')\n"}
        else:
            (self.folder / "main.sh").write_text(
                'exec 3>>save.txt\ncd "$HOME" || exit 1\necho ready\nread -r line\necho "$line" >&3\n')
            replacement = {"main.sh": "echo new\n"}
        self.zip = build("2.0.0", {"frameplayerx": None, **replacement}, top="Moon/", exe="run.sh")
        found = self.check(link=OTHER)
        inode = self.folder.stat().st_ino
        staged, resume = self.root / "staged", self.root / "resume"
        checkpoint = "        os.sync()\n" if after_staging else "            staged = tempfile.mkdtemp("
        self.assertIn(checkpoint, release._REMOTE)
        pause = (f"        import time\n        open({str(staged)!r}, 'w').close()\n"
                 f"        while not os.path.exists({str(resume)!r}): time.sleep(0.02)\n")
        marker = pause if after_staging else f"            open({str(staged)!r}, 'w').close()\n"
        script = release._REMOTE.replace(checkpoint, marker + checkpoint)
        with mock.patch.object(release, "_REMOTE", script), ThreadPoolExecutor(max_workers=1) as worker:
            try:
                job = worker.submit(self.apply, found) if after_staging else None
                if job:
                    deadline = time.monotonic() + 15
                    while not staged.exists() and not job.done() and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(staged.exists())
                with subprocess.Popen([str(launcher)], cwd=self.home, env={"HOME": str(self.home), "PYTHON": sys.executable},
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE) as app:
                    ready = app.stdout.readline()
                    proc = Path("/proc") / str(app.pid)
                    self.assertEqual((proc / "cwd").resolve(), self.home)
                    if directory:
                        handle = proc / "fd" / str(int(ready))
                        target = save.parent
                        self.assertNotIn(save, [fd.resolve() for fd in (proc / "fd").iterdir()])
                    else:
                        self.assertEqual(ready, b"ready\n")
                        handle, target = proc / "fd/3", save
                    if mapped:
                        self.assertNotIn(save, [fd.resolve() for fd in (proc / "fd").iterdir()])
                        self.assertTrue(any(b" rw-s " in line and line.endswith(os.fsencode(save))
                                            for line in (proc / "maps").read_bytes().splitlines()))
                    else:
                        self.assertEqual(handle.resolve(), target)
                    resume.touch()
                    with self.subTest("refuse while running"), self.assertRaisesRegex(frame_android.FrameError, "running"):
                        if job:
                            job.result(timeout=30)
                        else:
                            self.apply(found)
                    if not mapped:
                        with self.subTest("open descriptor still points into the live install"):
                            self.assertEqual(handle.resolve(), target)
                    app.communicate(b"new save\n", timeout=5)
                    self.assertEqual(app.returncode, 0)
            finally:
                resume.touch()
        expected = "save v2\n" if mapped else "initial\nnew save\n"
        if directory:
            expected = "initial\nlatest\n"
        self.assertEqual(save.read_text(), expected)
        self.assertEqual(staged.exists(), after_staging)
        self.assertEqual(self.folder.stat().st_ino, inode)
        self.assertFalse((self.home / "Moon.frame-control-backup").exists())
        # Once the process closes its files, the same update can safely proceed.
        self.apply(self.check())
        self.assertEqual((self.folder / "VERSION").read_text(), "2.0.0\n")
        self.assertEqual(save.read_text(), expected)
        backup = self.home / "Moon.frame-control-backup"
        self.assertEqual((backup / save.relative_to(self.folder)).read_text(), expected)

    def assert_running_handoff_refused(self, directory):
        self.import_moon()
        launcher = self.folder / "run.sh"
        launcher.write_text(f'#!/bin/sh\nexec /bin/sh "$HOME/{directory}/main.sh"\n')
        (self.folder / "main.sh").write_text("echo ready\nread -r line\n")
        self.zip = build("2.0.0", {"frameplayerx": None, "main.sh": "echo new"}, top="Moon/", exe="run.sh")
        found = self.check(link=OTHER)
        with subprocess.Popen(["/bin/sh", str(launcher)], cwd=self.home, env={"HOME": str(self.home)},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as app:
            self.assertEqual(app.stdout.readline(), b"ready\n")
            self.refuses("is running", lambda: self.apply(found))

    def test_zip_without_unix_modes_preserves_executable_helper(self):
        self.assert_helper_launches("helper")

    def test_zip_without_unix_modes_moves_helper_into_bin(self):
        self.assert_helper_launches("bin/helper")

    def test_zip_switches_from_interpreted_to_directly_executed_helper(self):
        self.assert_helper_launches("helper", interpreted=True)

    def test_windows_zip_writable_helper_still_launches_without_broad_permissions(self):
        self.assert_helper_launches("helper", windows=True)
        for name in ("run.sh", "helper", "bin/data"):
            mode = stat.S_IMODE((self.folder / name).stat().st_mode)
            self.assertEqual(mode & 0o111, 0 if name == "bin/data" else 0o100, name)
            self.assertEqual(mode & 0o022, 0, name)
        backup = self.home / "Moon.frame-control-backup/helper"
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o755)
        self.assertEqual((self.folder / "unix-example.sh").stat().st_mode & 0o111, 0)

    def test_dos_zip_without_modes_keeps_owner_execute_for_existing_shell_helper(self):
        self.import_moon()
        # The shell runs this executable text file without a shebang.
        launcher = self.folder / "run.sh"
        launcher.write_text('#!/bin/sh\n"$(dirname "$0")/helper"\n')
        launcher.chmod(0o755)
        for name in ("helper", "default-mode", "windows-mode", "unix-example"):
            (self.folder / name).write_text("echo old\n")
            (self.folder / name).chmod(0o755)
        (self.folder / "existing-data").write_text("old data\n")
        (self.folder / "existing-data").chmod(0o644)
        self.assertEqual(subprocess.check_output([str(launcher)], cwd=self.home), b"old\n")

        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr("Moon/run.sh", launcher.read_bytes())
            z.writestr("Moon/VERSION", "2.0.0\n")
            # The DOS archive bit keeps zipfile from substituting its default 0600.
            for name, system, attrs in (("helper", 0, 0x20), ("default-mode", 0, 0o600 << 16),
                                        ("windows-mode", 0, (stat.S_IFREG | 0o666) << 16),
                                        ("data", 0, 0x20), ("existing-data", 0, 0x20),
                                        ("unix-example", 3, (stat.S_IFREG | 0o600) << 16)):
                info = zipfile.ZipInfo("Moon/" + name)
                info.create_system = system
                info.external_attr = attrs
                z.writestr(info, "echo new\n")
        self.zip = out.getvalue()
        self.apply(self.check(link=OTHER))
        with self.subTest("updated launcher"):
            self.assertEqual(subprocess.check_output([str(launcher)], cwd=self.home), b"new\n")
        for name, mode in (("helper", 0o700), ("default-mode", 0o700), ("windows-mode", 0o700),
                           ("data", 0o600), ("existing-data", 0o600), ("unix-example", 0o600)):
            with self.subTest(name=name):
                self.assertEqual(stat.S_IMODE((self.folder / name).stat().st_mode), mode)
        self.assertEqual(stat.S_IMODE((self.home / "Moon.frame-control-backup/helper").stat().st_mode), 0o755)

    def assert_helper_launches(self, new_path, *, interpreted=False, windows=False):
        self.import_moon()
        helper = self.folder / "helper"
        helper.write_text("#!/bin/sh\necho old\n")
        helper.chmod(0o644 if interpreted else 0o755)
        if interpreted:
            # The opposite transition has an explicit non-executable mode in the ZIP.
            old_sample = self.folder / "example.sh"
            old_sample.write_text("#!/bin/sh\necho previous\n")
            old_sample.chmod(0o755)

        def wrapper(path, interpreter=""):
            return f'#!/bin/sh\nexec {interpreter}"$(dirname "$0")/{path}"\n'

        def entry(path):
            if not windows:
                return "Moon/" + path
            # Windows ZipFile.write can copy st_mode without Unix execute semantics.
            info = zipfile.ZipInfo("Moon/" + path)
            info.create_system = 0
            info.external_attr = (stat.S_IFREG | 0o666) << 16
            return info

        launcher = self.folder / "run.sh"
        launcher.write_text(wrapper("helper", "/bin/sh " if interpreted else ""))
        launcher.chmod(0o755)
        self.assertEqual(subprocess.check_output([str(launcher)], cwd=self.home), b"old\n")
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as z:
            z.writestr(entry("run.sh"), wrapper(new_path))
            z.writestr("Moon/VERSION", "2.0.0")
            z.writestr(entry(new_path), "#!/bin/sh\necho new\n")
            z.writestr(entry("bin/data"), "ordinary data")
            if windows:
                unix = zipfile.ZipInfo("Moon/unix-example.sh")
                unix.create_system = 3
                unix.external_attr = (stat.S_IFREG | 0o666) << 16
                z.writestr(unix, "#!/bin/sh\necho example\n")
            sample = zipfile.ZipInfo("Moon/example.sh")
            sample.external_attr = (stat.S_IFREG | 0o600) << 16
            z.writestr(sample, "#!/bin/sh\necho example\n")
        self.zip = out.getvalue()
        self.apply(self.check(link=OTHER))
        self.assertEqual(subprocess.check_output([str(launcher)], cwd=self.home), b"new\n")
        self.assertTrue(os.access(self.folder / new_path, os.X_OK))
        if interpreted or new_path != "helper":
            self.assertEqual((self.folder / new_path).stat().st_mode & 0o111, 0o100)
        for name in ("bin/data", "example.sh"):
            self.assertEqual((self.folder / name).stat().st_mode & 0o111, 0)

    def test_uppercase_scheme_survives_reload_and_apply(self):
        self.import_moon()
        found = self.check(link=OTHER.replace("https:", "HTTPS:"))
        self.apply(found)
        self.assertEqual(self.check()["current"], "2.0.0")

    def test_import_note_does_not_promise_updates_leave_launchers_untouched(self):
        item = next(x for x in server.imported_action({"action": "refresh"})["items"] if x["id"] == self.item)
        self.assertTrue(item["update"])
        self.assertNotIn("launcher and saves stay untouched", " ".join(item["notes"]))
        item["notes"] = ["Reference only — original Steam shortcut, launcher and saves stay untouched."]
        old = frame_existing.reconcile_items([item], frame_existing.probe_frame())[0]
        self.assertNotIn("launcher and saves stay untouched", " ".join(old["notes"]))

    def test_only_native_shortcuts_in_the_home_folder_can_update(self):
        rows = [({}, True), ({"kind": "flatpak"}, False), ({"status": "stale"}, False),
                ({"launcher": {"method": "steam_shortcut", "target": "/run/media/card/app/run.sh"}}, False),
                ({"launcher": {"method": "none"}}, False)]
        for change, expected in rows:
            item = {"kind": "shortcut", "status": "ready",
                    "launcher": {"method": "steam_shortcut", "target": "~/app/run.sh"}, **change}
            self.assertEqual(bool(frame_existing._update_source(item)), expected, change)

    def test_running_app_is_left_alone(self):
        found = self.check()
        app = subprocess.Popen(["sleep", "60"], cwd=self.folder)
        self.addCleanup(app.wait)
        self.addCleanup(app.kill)
        self.refuses("is running", lambda: self.apply(found))

    def test_running_script_with_shell_and_cwd_outside_the_app(self):
        self.import_moon()
        launcher = self.folder / "run.sh"
        launcher.write_text("#!/bin/sh\nread -r line\n")
        found = self.check(link=OTHER)
        with subprocess.Popen(["/bin/sh", str(launcher)], cwd=self.home, stdin=subprocess.PIPE) as app:
            self.assertIsNone(app.poll())
            self.refuses("is running", lambda: self.apply(found))

    def test_account_switched_during_copy(self):
        second = self.home / ".local/share/Steam/userdata/222222/config"
        second.mkdir(parents=True)
        (second / "shortcuts.vdf").write_bytes(build_shortcuts_vdf([]))
        found = self.check()

        def switch(src, dest):
            self.copy(src, dest)
            self.account = "222222"

        with mock.patch.object(frame_android, "_copy", side_effect=switch):
            self.refuses("account|changed|can't update", lambda: self.apply(found))
        self.assertEqual(self.account, "222222")

    def test_shortcut_removed_during_copy(self):
        found = self.check()
        before = snapshot_tree(self.folder)
        empty = build_shortcuts_vdf([])

        def remove(src, dest):
            self.copy(src, dest)
            self.hs["acct1_vdf"].write_bytes(empty)

        with mock.patch.object(frame_android, "_copy", side_effect=remove):
            with self.assertRaisesRegex(frame_android.FrameError, "shortcut|changed|can't update"):
                self.apply(found)
        self.assertEqual(self.hs["acct1_vdf"].read_bytes(), empty)
        self.assertEqual(snapshot_tree(self.folder), before)
        self.assertFalse((self.home / "frameplayerx.frame-control-backup").exists())

    def test_shortcut_repointed_after_unpack(self):
        self.assert_shortcut_change_refused(self.folder / "frameplayerx")

    def test_shortcut_switched_to_android_after_unpack(self):
        self.assert_shortcut_change_refused(self.folder / "frameplayerx.sh", "--open /home/example/Other.apk")
        items = server.imported_action({"action": "refresh"})["items"]
        self.assertEqual(next(x for x in items if x["id"] == self.item)["status"], "stale")

    def test_live_steam_options_changed_during_copy_with_unchanged_vdf(self):
        self.cef_shortcuts = [{"appid": 3200000301, "name": "FramePlayerX", "exe": str(self.folder / "frameplayerx.sh"),
                               "start_dir": "", "launch_options": ""}]
        found = self.check()

        def switch(src, dest):
            self.copy(src, dest)
            self.cef_shortcuts[0]["launch_options"] = "--open /home/example/Other.apk"

        with mock.patch.object(frame_android, "_copy", side_effect=switch):
            self.refuses("changed", lambda: self.apply(found))

    def assert_shortcut_change_refused(self, launcher, options=""):
        found = self.check()
        before = snapshot_tree(self.folder)
        replacement = build_shortcuts_vdf([{"appid": 3200000301, "name": "FramePlayerX",
                                            "exe": f'"{launcher}"', "start_dir": f'"{self.folder}"',
                                            "launch_options": options}])
        change = f'        with open({str(self.hs["acct1_vdf"])!r}, "wb") as f: f.write({replacement!r})\n'
        script = release._REMOTE.replace("        os.sync()\n", change)
        with mock.patch.object(release, "_REMOTE", script), self.assertRaisesRegex(frame_android.FrameError, "changed"):
            self.apply(found)
        self.assertEqual(self.hs["acct1_vdf"].read_bytes(), replacement)
        self.assertEqual(snapshot_tree(self.folder), before)

    def test_apply_requires_the_headset_that_was_checked(self):
        found = self.check()
        with mock.patch.object(server, "start_job") as job:
            self.refuses("changed", lambda: server.imported_action({
                "action": "apply-release", "id": self.item, "headset_id": "1234567890abcdef", "token": found["token"]}))
            job.assert_not_called()

    def test_same_alias_and_import_id_on_another_headset_refused_before_fetch(self):
        displayed = self.headset
        self.hs = make_synthetic_headset(self.root / "other", machine_id="synthetic-headset-beta-0002")
        self.home = self.hs["home"]
        self.folder = self.home / "frameplayerx"
        self.install(build("1.0.0-beta.4"))
        self.shortcut(self.folder / "frameplayerx.sh")
        self.assertEqual(self.import_app("FramePlayerX"), self.item)
        self.assertNotEqual(self.headset, displayed)
        self.refuses("headset|Frame|changed", lambda: self.check(headset_id=displayed))
        self.fetched.assert_not_called()

    def test_changed_headset_device_or_folder_stops_before_the_swap(self):
        found = self.check()
        self.device = "unit-b"
        self.refuses("not registered|changed", lambda: self.apply(found))
        self.device = "unit-a"
        found = self.check()
        copy = self.home / "copy"
        shutil.copytree(self.folder, copy, symlinks=True)
        self.folder.rename(self.home / "moved")
        copy.rename(self.folder)
        self.refuses("changed", lambda: self.apply(found))
        found = self.check()
        (self.hs["etc"] / "machine-id").write_text("another-headset")
        self.refuses("not registered|changed", lambda: self.apply(found))
        self.assertLessEqual(self.download.call_count, 1)

    def test_bad_packages_leave_the_installed_app(self):
        def raw(*entries):
            out = io.BytesIO()
            with zipfile.ZipFile(out, "w") as z:
                for name, mode in (("frameplayerx/frameplayerx.sh", stat.S_IFREG | 0o755), *entries):
                    info = zipfile.ZipInfo(name)
                    info.external_attr = mode << 16
                    z.writestr(info, "x")
            return out.getvalue()
        cases = [("unsafe path", raw(("frameplayerx/../../evil", stat.S_IFREG | 0o644))),
                 ("unsafe path", raw(("/evil", stat.S_IFREG | 0o644))),
                 ("link or an unsafe", raw(("frameplayerx/lib", stat.S_IFLNK | 0o777))),
                 ("same name", raw(("frameplayerx/a", stat.S_IFREG | 0o644), ("frameplayerx/a/b", stat.S_IFREG | 0o644))),
                 ("laid out differently", build("1.0.0", top="frameplayerx/inner/")),
                 ("Couldn't finish", b"not a zip")]
        for pattern, data in cases:
            with self.subTest(pattern):
                self.zip = data
                self.refuses(pattern, lambda: self.apply(self.check()))

    def two_launchers(self, *, shared, register_sun=True, parent=None):
        rows = []
        for appid, name in ((3200000302, "Moon"), (3200000303, "Sun")):
            folder = (parent or self.home) / ("Tools" if shared else name)
            folder.mkdir(exist_ok=True)
            exe = folder / name.lower()
            exe.write_text(f"#!/bin/sh\necho {name}-1\n")
            exe.chmod(0o755)
            rows.append({"appid": appid, "name": name, "exe": f'"{exe}"', "start_dir": f'"{folder}"'})
        registered = rows if register_sun else rows[:1]
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(registered))
        self.tools = {}
        for row in registered:
            item_id = self.import_app(row["name"])
            self.tools[row["name"]] = item_id, self.revision
        return rows

    def check_tool(self, name, extra=(), *, executables=()):
        self.item, self.revision = self.tools[name]
        exe = name.lower()
        version = "3.0.0" if name == "Moon" else "2.0.0"
        self.zip = build(version, {"frameplayerx": None, "lib/libavcodec.so": None, **dict(extra)},
                         top="", exe=exe, executables=executables)
        self.manifest = {"top": {"name": name}, "file": {"exe": exe}, "tag": "v" + version}
        result = self.check(link=f"https://apps.example.org/{exe}.json")
        self.tools[name] = self.item, self.revision
        return result

    def shell_launchers(self, *, shared=True):
        rows = self.two_launchers(shared=shared, register_sun=False)
        folder = self.home / ("Tools" if shared else "Sun")
        (folder / "sun").rename(folder / "run.sh")
        rows[1].update(exe='"/bin/sh"', launch_options="./run.sh")
        return rows

    def check_moon_with_wrapper(self, *, executable=False):
        # Moon's ZIP would overwrite Sun's script if both use the same folder.
        return self.check_tool("Moon", {"moon": "#!/bin/sh\necho Moon-3\n",
                                        "run.sh": '#!/bin/sh\nexec "$(dirname "$0")/moon"\n'},
                               executables=("run.sh",) if executable else ())

    def import_shell_sun(self):
        sun = self.import_app("Sun")
        items = server.imported_action({"action": "refresh"})["items"]
        item = next(row for row in items if row["id"] == sun)
        self.assertEqual(item["status"], "ready")
        self.assertTrue(item["launch_supported"])

    def test_shell_shortcut_script_in_the_same_folder_blocks_an_offer(self):
        rows = self.shell_launchers()
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
        self.import_shell_sun()
        self.assertEqual(subprocess.check_output(["/bin/sh", "./run.sh"], cwd=self.home / "Tools"), b"Sun-1\n")
        self.refuses("folder|shared|shortcut", self.check_moon_with_wrapper)
        self.download.assert_not_called()
        self.assertEqual(self.moon_details()["update"]["link"], "")

    def test_quoted_shell_script_on_another_account_still_claims_the_folder(self):
        rows = self.shell_launchers()
        script = self.home / "Tools/run.sh"
        rows[1].update(start_dir=f'"{self.home}"', launch_options=f'"{script}" --profile "Living Room"')
        second = self.home / ".local/share/Steam/userdata/222222/config"
        second.mkdir(parents=True)
        (second / "shortcuts.vdf").write_bytes(build_shortcuts_vdf(rows[1:]))
        self.account = "222222"
        self.import_shell_sun()
        self.account = "111111"
        self.refuses("folder|shared|shortcut", self.check_moon_with_wrapper)
        self.download.assert_not_called()

    def test_separate_shell_script_keeps_running_even_with_an_argument_in_moons_folder(self):
        rows = self.shell_launchers(shared=False)
        rows[1]["launch_options"] = f'./run.sh "{self.home}/Moon/run.sh"'
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
        self.import_shell_sun()
        self.apply(self.check_moon_with_wrapper())
        self.assertEqual(subprocess.check_output(["/bin/sh", "./run.sh"], cwd=self.home / "Moon"), b"Moon-3\n")
        self.assertEqual(subprocess.check_output(["/bin/sh", "./run.sh", str(self.home / "Moon/run.sh")],
                                                 cwd=self.home / "Sun"), b"Sun-1\n")

    def test_live_interpreter_and_quoted_script_alias_block_download(self):
        rows = self.shell_launchers()
        found = self.check_moon_with_wrapper()
        alias = self.home / "Shared Tools"
        alias.symlink_to(self.home / "Tools")
        self.cef_shortcuts = [{**rows[1], "start_dir": f'"{self.home}"',
                               "launch_options": '-e -- "./Shared Tools/run.sh" --quiet'}]
        self.refuses("folder|shared|shortcut|changed", lambda: self.apply(found))
        self.download.assert_not_called()

    def test_script_operand_can_be_in_exe_or_relative_to_start_dir(self):
        rows = self.shell_launchers()
        for exe, start_dir, options in [
            ('"/bin/sh" -e "./run.sh"', '"~/Tools"', '--quiet'),
            ('"/bin/sh"', '"Tools"', 'run.sh --quiet'),
            ('"/usr/bin/env"', '"~/Tools"', 'LANG=C /bin/sh ./run.sh'),
            ('"/usr/bin/env"', '"~/Tools"', './run.sh'),
        ]:
            with self.subTest(exe=exe, start_dir=start_dir, options=options):
                self.cef_shortcuts = [dict(rows[1], exe=exe, start_dir=start_dir, launch_options=options)]
                self.refuses("folder|shared|shortcut", self.check_moon_with_wrapper)
        self.download.assert_not_called()

    def test_env_program_argument_does_not_claim_the_argument_folder(self):
        rows = self.shell_launchers(shared=False)
        note = self.home / "Moon/notes.txt"
        note.write_text("keep")
        rows[1].update(exe='"/usr/bin/env"', launch_options=f'LANG=C ./run.sh "{note}"')
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
        self.apply(self.check_moon_with_wrapper())
        self.assertEqual(note.read_text(), "keep")
        self.assertEqual(subprocess.check_output(["./run.sh", str(note)], cwd=self.home / "Sun"), b"Sun-1\n")

    def test_ambiguous_shell_command_in_shared_working_folder_is_not_evaluated(self):
        rows = self.shell_launchers()
        rows[1]["launch_options"] = """-c 'echo ran > probe-marker && exec ./run.sh'"""
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
        self.refuses("folder|shared|shortcut|installer", self.check_moon_with_wrapper)
        self.download.assert_not_called()

    def nested_tools(self):
        self.apps = self.home / "Apps"
        self.apps.mkdir(exist_ok=True)
        rows = self.two_launchers(shared=True, register_sun=False, parent=self.apps)
        self.folder = self.apps / "Tools"
        (self.folder / "sun").rename(self.folder / "run.sh")
        rows[1].update(exe='"/bin/bash"', start_dir=f'"{self.apps}"', launch_options='--noprofile "Tools/run.sh"')
        return rows

    def test_bash_flag_and_parent_start_dir_do_not_hide_another_apps_script(self):
        rows = self.nested_tools()
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
        self.import_shell_sun()
        self.assertEqual(subprocess.check_output(["/bin/bash", "--noprofile", "Tools/run.sh"], cwd=self.apps),
                         b"Sun-1\n")
        self.refuses("folder|shared|shortcut", self.check_moon_with_wrapper)
        self.download.assert_not_called()
        self.assertEqual(self.moon_details()["update"]["link"], "")

    def test_interpreter_flags_in_exe_and_options_resolve_script_from_parent(self):
        rows = self.nested_tools()
        (self.folder / "run.py").write_text("print('Sun-1')\n")
        for exe, options in [
            ('"/bin/bash" --noprofile "Tools/run.sh"', "--quiet"),
            ('"/bin/bash"', '--norc -e -- "Tools/run.sh" --quiet'),
            ('"/usr/bin/python3"', '-B "Tools/run.py" --verbose'),
            ('"/usr/bin/python3" -B', '-W ignore Tools/run.py'),
            ('"/usr/bin/env"', 'LANG=C bash --noprofile Tools/run.sh'),
        ]:
            with self.subTest(exe=exe, options=options):
                self.cef_shortcuts = [dict(rows[1], exe=exe, launch_options=options)]
                self.refuses("folder|shared|shortcut", self.check_moon_with_wrapper)
        self.download.assert_not_called()

    def test_script_in_another_folder_can_take_an_installed_data_file_as_an_argument(self):
        rows = self.nested_tools()
        sun = self.apps / "Sun"
        sun.mkdir()
        (self.folder / "run.sh").rename(sun / "run.sh")
        note = self.folder / "notes.txt"
        note.write_text("mine")
        rows[1]["launch_options"] = f'--noprofile Sun/run.sh "{note}"'
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
        self.import_shell_sun()
        command = ["/bin/bash", "--noprofile", "Sun/run.sh", str(note)]
        self.assertEqual(subprocess.check_output(command, cwd=self.apps), b"Sun-1\n")
        self.apply(self.check_moon_with_wrapper())
        self.assertEqual(subprocess.check_output(command, cwd=self.apps), b"Sun-1\n")
        self.assertEqual(note.read_text(), "mine")

    def test_opaque_command_from_parent_is_not_evaluated_or_assumed_independent(self):
        rows = self.nested_tools()
        for exe, options in [
            ('"/bin/bash"', """-c 'echo ran > probe-marker && exec Tools/run.sh'"""),
            ('"/bin/bash"', '--noprofile "$APP/run.sh"'),
            ('"/usr/bin/env"', 'PATH="$APP:/bin" run.sh'),
        ]:
            with self.subTest(options=options):
                rows[1].update(exe=exe, launch_options=options)
                self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
                self.refuses("folder|shared|shortcut|installer", self.check_moon_with_wrapper)
        self.download.assert_not_called()

    def second_account_vdf(self):
        folder = self.home / ".local/share/Steam/userdata/222222/config"
        folder.mkdir(parents=True)
        return folder / "shortcuts.vdf"

    def bash_search(self, sun, path):
        return dict(sun, exe='"/usr/bin/env"', launch_options=f'PATH="{path}" /bin/bash --noprofile run.sh')

    def assert_other_account_owns_script(self, sun, command, *, synced=False):
        path = self.second_account_vdf()
        original = build_shortcuts_vdf([sun])
        if synced:
            target = self.home / "synced.vdf"
            target.write_bytes(original)
            path.symlink_to(target)
            self.cef_shortcuts = [sun]
        else:
            path.write_bytes(original)
        self.account = "222222"
        self.import_shell_sun()
        self.account = "111111"
        self.cef_shortcuts = []
        self.assertEqual(subprocess.check_output(command, cwd=self.apps), b"Sun-1\n")
        self.refuses("folder|shared|shortcut|installer", lambda: self.check_moon_with_wrapper(executable=True))
        self.download.assert_not_called()
        self.assertEqual(self.moon_details()["update"]["link"], "")
        self.assertEqual(path.is_symlink(), synced)
        self.assertEqual(path.read_bytes(), original)

    def test_bash_finds_another_accounts_bare_script_on_env_path(self):
        _, sun = self.nested_tools()
        path = f"{self.folder}:/usr/bin:/bin"
        command = ["/usr/bin/env", f"PATH={path}", "/bin/bash", "--noprofile", "run.sh"]
        self.assert_other_account_owns_script(self.bash_search(sun, path), command)

    def test_bash_search_cannot_gain_an_earlier_script_from_the_zip(self):
        _, sun = self.nested_tools()
        other = self.apps / "Sun"
        other.mkdir()
        (self.folder / "run.sh").rename(other / "run.sh")
        path = f"{self.folder}:{other}:/usr/bin:/bin"
        command = ["/usr/bin/env", f"PATH={path}", "/bin/bash", "--noprofile", "run.sh"]
        self.assert_other_account_owns_script(self.bash_search(sun, path), command)

    def test_bash_prefers_existing_working_directory_script_over_path(self):
        moon, sun = self.nested_tools()
        (self.apps / "run.sh").write_text("echo independent\n")
        path = f"{self.folder}:/usr/bin:/bin"
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([moon, self.bash_search(sun, path)]))
        self.apply(self.check_moon_with_wrapper(executable=True))
        command = ["/usr/bin/env", f"PATH={path}", "/bin/bash", "--noprofile", "run.sh"]
        self.assertEqual(subprocess.check_output(command, cwd=self.apps), b"independent\n")

    def test_bash_prefers_an_earlier_independent_path_script(self):
        moon, sun = self.nested_tools()
        other = self.apps / "Sun"
        other.mkdir()
        script = other / "run.sh"
        script.write_text("#!/bin/sh\necho independent\n")
        script.chmod(0o755)
        path = f"{other}:{self.folder}:/usr/bin:/bin"
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([moon, self.bash_search(sun, path)]))
        self.apply(self.check_moon_with_wrapper(executable=True))
        command = ["/usr/bin/env", f"PATH={path}", "/bin/bash", "--noprofile", "run.sh"]
        self.assertEqual(subprocess.check_output(command, cwd=self.apps), b"independent\n")

    def test_bash_plus_option_does_not_hide_another_accounts_script(self):
        _, sun = self.nested_tools()
        sun["launch_options"] = "+x Tools/run.sh"
        self.assert_other_account_owns_script(sun, ["/bin/bash", "+x", "Tools/run.sh"])

    def test_bash_end_of_options_and_data_arguments_are_not_flags(self):
        moon, sun = self.nested_tools()
        script = self.apps / "+x"
        script.write_text("echo independent\n")
        sun["launch_options"] = "-- +x Tools/run.sh"
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([moon, sun]))
        self.apply(self.check_moon_with_wrapper(executable=True))
        command = ["/bin/bash", "--", "+x", "Tools/run.sh"]
        self.assertEqual(subprocess.check_output(command, cwd=self.apps), b"independent\n")

    def test_another_accounts_symlinked_vdf_cannot_hide_its_launcher(self):
        _, sun = self.nested_tools()
        script = self.folder / "run.sh"
        sun.update(exe=f'"{script}"', launch_options="")
        self.assert_other_account_owns_script(sun, [str(script)], synced=True)

    def test_missing_vdf_is_distinct_from_incomplete_account_scan(self):
        self.nested_tools()
        path = self.second_account_vdf()
        self.assertIn("token", self.check_moon_with_wrapper())
        path.symlink_to(self.home / "unavailable.vdf")
        self.refuses("shortcut|account|installer", self.check_moon_with_wrapper)
        self.assertTrue(path.is_symlink())
        self.download.assert_not_called()

    def test_incomplete_shortcut_sources_cannot_authorize_an_update(self):
        _, sun = self.nested_tools()
        path = self.second_account_vdf()
        empty = build_shortcuts_vdf([])
        for invalid in (b"", empty[:-1], empty + build_shortcuts_vdf([sun]), build_shortcuts_vdf([{"exe": ""}])):
            with self.subTest(size=len(invalid)):
                path.write_bytes(invalid)
                self.refuses("shortcut|account|installer", self.check_moon_with_wrapper)
        path.write_bytes(empty)
        self.cef_shortcuts = [dict(sun, exe="")]
        self.refuses("shortcut|installer", self.check_moon_with_wrapper)
        self.download.assert_not_called()

    def test_linked_config_and_nonregular_shortcut_file_are_not_empty_accounts(self):
        self.nested_tools()
        path = self.second_account_vdf()
        moved = self.home / "synced-config"
        path.parent.rename(moved)
        path.parent.symlink_to(moved, target_is_directory=True)
        self.refuses("shortcut|account|installer", self.check_moon_with_wrapper)
        path.parent.unlink()
        moved.rename(path.parent)
        path.mkdir()
        self.refuses("shortcut|account|installer", self.check_moon_with_wrapper)
        self.download.assert_not_called()

    def test_unknown_bash_search_and_option_forms_are_not_script_identity(self):
        _, sun = self.nested_tools()
        for options in ("run.sh", "+o noclobber Tools/run.sh", "+c 'echo ran > marker'"):
            with self.subTest(options=options):
                self.cef_shortcuts = [dict(sun, launch_options=options)]
                self.refuses("shortcut|installer", self.check_moon_with_wrapper)
        self.download.assert_not_called()

    def test_skipped_account_directory_cannot_hide_a_shortcut_before_download(self):
        _, sun = self.nested_tools()
        path = self.second_account_vdf()
        path.write_bytes(build_shortcuts_vdf([]))
        found = self.check_moon_with_wrapper(executable=True)
        path.write_bytes(build_shortcuts_vdf([sun]))
        account = path.parent.parent
        moved = self.home / "synced-account"
        account.rename(moved)
        account.symlink_to(moved, target_is_directory=True)
        self.refuses("shortcut|account|changed|installer", lambda: self.apply(found))
        self.download.assert_not_called()

    def test_late_bash_launchers_in_live_steam_stop_download(self):
        _, sun = self.nested_tools()
        for row in (self.bash_search(sun, "Tools:/usr/bin:/bin"), dict(sun, launch_options="+x Tools/run.sh")):
            with self.subTest(options=row["launch_options"]):
                self.cef_shortcuts = []
                found = self.check_moon_with_wrapper(executable=True)
                self.cef_shortcuts = [row]
                self.refuses("folder|shortcut|changed|installer", lambda: self.apply(found))
        self.download.assert_not_called()

    def test_other_accounts_vdf_link_introduced_during_copy_stops_staging(self):
        _, sun = self.nested_tools()
        sun.update(exe=f'"{self.folder}/run.sh"', launch_options="")
        path = self.second_account_vdf()
        target = self.home / "synced.vdf"
        target.write_bytes(build_shortcuts_vdf([sun]))
        found = self.check_moon_with_wrapper(executable=True)
        before = snapshot_tree(self.folder)

        def link_after_copy(src, dest):
            self.copy(src, dest)
            path.symlink_to(target)

        with mock.patch.object(frame_android, "_copy", side_effect=link_after_copy):
            with self.assertRaisesRegex(frame_android.FrameError, "shortcut|account|changed|installer"):
                self.apply(found)
        self.assertTrue(path.is_symlink())
        self.assertEqual(snapshot_tree(self.folder), before)

    def test_bash_script_appearing_on_path_after_staging_stops_exchange(self):
        _, sun = self.nested_tools()
        path = self.second_account_vdf()
        found = self.check_moon_with_wrapper(executable=True)
        self.assert_new_shortcut_blocks_swap([self.bash_search(sun, "Tools:/bin")], found,
                                             path=path, folder=self.folder)

    def test_bash_plus_option_introduced_after_staging_stops_exchange(self):
        _, sun = self.nested_tools()
        sun["launch_options"] = "+x Tools/run.sh"
        path = self.second_account_vdf()
        found = self.check_moon_with_wrapper(executable=True)
        self.assert_new_shortcut_blocks_swap([sun], found, path=path, folder=self.folder)

    def test_other_accounts_vdf_link_after_staging_stops_exchange(self):
        _, sun = self.nested_tools()
        sun.update(exe=f'"{self.folder}/run.sh"', launch_options="")
        path = self.second_account_vdf()
        target = self.home / "synced.vdf"
        target.write_bytes(build_shortcuts_vdf([sun]))
        found = self.check_moon_with_wrapper(executable=True)
        self.assert_new_shortcut_blocks_swap([sun], found, path=path, folder=self.folder, link=target)
        self.assertTrue(path.is_symlink())

    def test_env_path_on_another_account_selects_a_program_in_the_shared_folder(self):
        rows = self.nested_tools()
        path = f"{self.folder}:/usr/bin:/bin"
        rows[1].update(exe='"/usr/bin/env"', start_dir=f'"{self.folder}"', launch_options=f'PATH="{path}" run.sh')
        self.second_account_vdf().write_bytes(build_shortcuts_vdf(rows[1:]))
        self.account = "222222"
        self.import_shell_sun()
        self.assertEqual(subprocess.check_output(["/usr/bin/env", f"PATH={path}", "run.sh"], cwd=self.folder),
                         b"Sun-1\n")
        self.account = "111111"
        self.refuses("folder|shared|shortcut", lambda: self.check_moon_with_wrapper(executable=True))
        self.download.assert_not_called()

    def test_env_path_uses_first_executable_and_ignores_later_data_arguments(self):
        rows = self.nested_tools()
        sun = self.apps / "Sun"
        sun.mkdir()
        (sun / "run.sh").write_text("#!/bin/sh\necho independent\n")
        (sun / "run.sh").chmod(0o755)
        rows[1].update(exe='"/usr/bin/env"', launch_options='PATH=Sun:Tools run.sh Tools/run.sh')
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
        self.apply(self.check_moon_with_wrapper(executable=True))
        self.assertEqual(subprocess.check_output(["/usr/bin/env", "PATH=Sun:Tools", "run.sh", "Tools/run.sh"],
                                                 cwd=self.apps), b"independent\n")

    def test_env_path_cannot_gain_a_new_earlier_launcher_from_the_zip(self):
        rows = self.nested_tools()
        sun = self.apps / "Sun"
        sun.mkdir()
        (self.folder / "run.sh").rename(sun / "run.sh")
        rows[1].update(exe='"/usr/bin/env"', launch_options='PATH=Tools:Sun run.sh')
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
        self.assertEqual(subprocess.check_output(["/usr/bin/env", "PATH=Tools:Sun", "run.sh"], cwd=self.apps),
                         b"Sun-1\n")
        self.refuses("folder|shared|shortcut|installer", lambda: self.check_moon_with_wrapper(executable=True))
        self.download.assert_not_called()

    def test_live_env_search_paths_cannot_hide_a_launcher_before_download(self):
        rows = self.nested_tools()
        alias = self.apps / "Other Name"
        alias.symlink_to(self.folder)
        for path, start in [("Tools:/bin", self.apps), ("./Missing:Tools", self.apps),
                            ('"Other Name":/bin', self.apps), (":/bin", self.folder), ("", self.folder)]:
            with self.subTest(path=path):
                self.cef_shortcuts = []
                found = self.check_moon_with_wrapper()
                self.cef_shortcuts = [dict(rows[1], exe='"/usr/bin/env"', start_dir=f'"{start}"',
                                           launch_options=f'PATH={path} run.sh')]
                self.refuses("folder|shared|shortcut|changed", lambda: self.apply(found))
        self.download.assert_not_called()

    def test_flagged_shell_shortcut_added_during_copy_stops_the_update(self):
        rows = self.nested_tools()
        found = self.check_moon_with_wrapper()
        before = snapshot_tree(self.folder)

        def add_shortcut(src, dest):
            self.copy(src, dest)
            self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))

        with mock.patch.object(frame_android, "_copy", side_effect=add_shortcut):
            with self.assertRaisesRegex(frame_android.FrameError, "folder|shared|shortcut|changed"):
                self.apply(found)
        self.assertEqual(snapshot_tree(self.folder), before)

    def test_other_accounts_env_path_added_after_staging_prevents_exchange(self):
        rows = self.nested_tools()
        rows[1].update(exe='"/usr/bin/env"', launch_options=f'PATH="{self.folder}:/bin" run.sh')
        path = self.second_account_vdf()
        path.write_bytes(build_shortcuts_vdf([]))
        self.assert_new_shortcut_blocks_swap(rows[1:], self.check_moon_with_wrapper(), path=path, folder=self.folder)

    def test_interpreter_shortcut_added_during_copy_prevents_staging(self):
        rows = self.shell_launchers()
        found = self.check_moon_with_wrapper()

        def add_shortcut(src, dest):
            self.copy(src, dest)
            self.cef_shortcuts = rows[1:]

        with mock.patch.object(frame_android, "_copy", side_effect=add_shortcut):
            self.refuses("folder|shared|shortcut|changed", lambda: self.apply(found))
        self.assertEqual(subprocess.check_output(["/bin/sh", "./run.sh"], cwd=self.home / "Tools"), b"Sun-1\n")

    def test_interpreter_shortcut_added_after_staging_prevents_the_swap(self):
        rows = self.shell_launchers()
        self.assert_new_shortcut_blocks_swap(rows, self.check_moon_with_wrapper())
        self.assertEqual(subprocess.check_output(["/bin/sh", "./run.sh"], cwd=self.home / "Tools"), b"Sun-1\n")

    def test_two_shortcuts_cannot_claim_one_unversioned_install_folder(self):
        self.two_launchers(shared=True)
        for name in ("Sun", "Moon"):
            with self.subTest(name=name):
                self.refuses("folder|directory|shared|shortcut", lambda: self.check_tool(name))
        self.download.assert_not_called()
        self.assertFalse((self.home / "Tools/VERSION").exists())
        rows = server.imported_action({"action": "refresh"})["items"]
        self.assertEqual([x["update"]["link"] for x in rows if x["name"] in ("Moon", "Sun")], ["", ""])

    def test_separate_install_folders_keep_independent_versions_and_offers(self):
        self.two_launchers(shared=False)
        self.assertIn("token", self.check_tool("Sun"))
        self.apply(self.check_tool("Moon"))
        self.assertEqual((self.home / "Moon/VERSION").read_text().strip(), "3.0.0")
        self.assertEqual(subprocess.check_output([self.home / "Sun/sun"], text=True).strip(), "Sun-1")
        sun = self.check_tool("Sun")
        self.assertIsNone(sun["current"])
        self.assertIn("token", sun)

    def test_new_shortcut_sharing_the_folder_invalidates_an_offer_before_download(self):
        rows = self.two_launchers(shared=True, register_sun=False)
        found = self.check_tool("Moon")
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(rows))
        self.refuses("folder|directory|shared|shortcut|changed", lambda: self.apply(found))
        self.download.assert_not_called()

    def test_unimported_shortcut_in_another_account_also_shares_the_folder(self):
        rows = self.two_launchers(shared=True, register_sun=False)
        second = self.home / ".local/share/Steam/userdata/222222/config"
        second.mkdir(parents=True)
        (second / "shortcuts.vdf").write_bytes(build_shortcuts_vdf(rows[1:]))
        self.refuses("folder|directory|shared|shortcut", lambda: self.check_tool("Moon"))

    def test_live_shortcut_through_an_alias_shares_the_folder_before_steam_writes_it(self):
        rows = self.two_launchers(shared=True, register_sun=False)
        (self.home / "Alias").symlink_to(self.home / "Tools")
        self.cef_shortcuts = [{**rows[1], "exe": '"./sun"', "start_dir": '"~/Alias"'}]
        self.refuses("folder|directory|shared|shortcut", lambda: self.check_tool("Moon"))

    def test_second_launcher_registered_after_staging_prevents_the_swap(self):
        rows = self.two_launchers(shared=True, register_sun=False)
        self.assert_new_shortcut_blocks_swap(rows, self.check_tool("Moon"))

    def assert_new_shortcut_blocks_swap(self, rows, found, *, path=None, folder=None, link=None):
        folder = folder or self.home / "Tools"
        before = snapshot_tree(folder)
        path, replacement = path or self.hs["acct1_vdf"], build_shortcuts_vdf(rows)
        change = f'        with open({str(path)!r}, "wb") as f: f.write({replacement!r})\n'
        if link is not None:
            change = f'        os.symlink({str(link)!r}, {str(path)!r})\n'
        script = release._REMOTE.replace("        os.sync()\n", change)
        with mock.patch.object(release, "_REMOTE", script):
            with self.assertRaisesRegex(frame_android.FrameError, "folder|directory|shared|shortcut|changed"):
                self.apply(found)
        self.assertEqual(path.read_bytes(), replacement)
        self.assertEqual(snapshot_tree(folder), before)
        self.assertFalse(folder.with_name(folder.name + ".frame-control-backup").exists())

    def test_shared_folder_and_damaged_copy_are_refused(self):
        found = self.check()
        with mock.patch.object(frame_android, "_copy", side_effect=lambda s, d: (self.home / d).write_bytes(b"cut")):
            self.refuses("damaged", lambda: self.apply(found))
        for n in range(12):
            (self.folder / f"holiday{n}.mp4").write_text("video")
        self.refuses("holds other files", lambda: self.apply(self.check()))

    def test_restricting_just_the_app_root_after_staging_stops_the_swap(self):
        self.folder.chmod(0o755)
        inode = self.folder.stat().st_ino
        found = self.check()
        sync = "        os.sync()\n"
        self.assertIn(sync, release._REMOTE)
        changed = release._REMOTE.replace(sync, "        os.chmod(ROOT, 0o700)\n")
        with mock.patch.object(release, "_REMOTE", changed), self.subTest("refuse stale permissions"):
            self.refuses("changed", lambda: self.apply(found))
        self.assertEqual((self.folder.stat().st_ino, stat.S_IMODE(self.folder.stat().st_mode)), (inode, 0o700))
        self.assertFalse((self.home / "frameplayerx.frame-control-backup").exists())
        self.assertFalse(list(self.home.glob(".frameplayerx.frame-update-*")))

    def test_change_during_the_update_and_failed_swap_restore_everything(self):
        real = release._REMOTE
        for pattern, old, new in (
                ("changed", "        os.sync()\n", '        open(os.path.join(ROOT, "save"), "w").close(); os.unlink(os.path.join(ROOT, "save")); '
                                                   'os.utime(os.path.join(ROOT, "VERSION"), (1, 1))\n'),
                ("Couldn't finish", "        exchange(staged, ROOT)\n", "        raise OSError(28, 'No space left on device')\n")):
            with self.subTest(pattern), mock.patch.object(release, "_REMOTE", real.replace(old, new)):
                self.assertNotEqual(release._REMOTE, real)
                self.refuses(pattern, lambda: self.apply(self.check()))
                self.assertFalse(list(self.home.glob(".frameplayerx.frame-update-*")))

    def test_background_job_reports_the_result(self):
        found = self.check()
        body = {"action": "apply-release", "id": self.item, "token": found["token"], "headset_id": self.headset}
        job = server.imported_action(body)["job"]
        for _ in range(200):
            state = server._jobs[job]
            if state.get("done"):
                break
            time.sleep(0.05)
        self.assertIsNone(state.get("error"))
        self.assertIn("Updated FramePlayerX", state["message"])
        with self.assertRaisesRegex(server.Failure, "expired"):
            server.imported_action(body)


if __name__ == "__main__":
    unittest.main()
