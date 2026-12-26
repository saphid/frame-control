"""Deleting an imported app from the Frame (ui/frame_existing_delete.py).

The real scripts run against a synthetic Frame in a temporary folder.
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ui"))

import frame_android  # noqa: E402
import frame_existing  # noqa: E402
import frame_existing_delete  # noqa: E402
import server  # noqa: E402
from test_frame_existing import build_shortcuts_vdf, make_synthetic_headset, make_test_apk, snapshot_tree  # noqa: E402

ACCOUNT = "111111"
GAME, PLAYER = 3200000201, 3200000101


@unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc on a synthetic Frame")
class DeleteImportedAppTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="fc-delete-test-")
        self.addCleanup(tmp.cleanup)
        # As on the Frame, where the probe reports real paths.
        root = Path(tmp.name).resolve()
        data_dir = root / "data"
        data_dir.mkdir()
        self.hs = make_synthetic_headset(root / "headset")
        self.home = self.hs["home"]
        android = self.home / 'Applications/Android'
        (android / 'org.escape.link').unlink()
        for package in ('org.fc.managed', 'org.external.vrgame'):
            shutil.copyfile(frame_android.LAUNCHER, android / package / 'launch.sh')
        self.write(android / 'org.external.vrgame/instance.id', '2800002223')
        player = self.hs['ext_and_dir']
        (player / 'player.apk').rename(player / 'app.apk')
        shutil.copyfile(frame_android.LAUNCHER, player / 'run-lepton.sh')
        self.steam = {"running": True, "active_account": ACCOUNT, "running_appids": []}
        self.commands = []
        self.shortcuts_removed = []
        self.refs = {}
        self.shortcut_error = None
        self.before_delete = None
        self.lose_reply = False
        self.mounts = root / 'mountinfo'
        self.mounts.write_text('1 0 8:1 / / rw - ext4 /dev/test rw\n')
        self.proc = root / 'proc'
        self.proc.mkdir()
        self.track_process(os.getpid())

        self.game = self.home / "Games/Moon Lander"
        self.write("Games/Moon Lander/moon.sh", "#!/bin/sh\necho moon\n")
        self.write("Games/Moon Lander/data/levels.bin", "x" * 5000)
        self.write("Games/Keep Me/other.txt", "other")
        self.rows = [
            self.shortcut(GAME, "Moon Lander", self.game / "moon.sh"),
            self.shortcut(PLAYER, "Quest Media Player", self.hs["ext_and_dir"] / "run-lepton.sh"),
            self.shortcut(3200000103, "Heroic Games", self.hs["heroic"]),
            {"appid": 3200000104, "name": "Firefox", "exe": f'"{self.hs["bin"]}/flatpak"',
             "launch_options": "run org.mozilla.firefox"},
            {**self.shortcut(3200000105, "Valve Client Build", self.home / "devkit-game/ValveClientBuild/game.exe"),
             "devkit_gameid": "ValveClientBuild"},
        ]
        flatpak = self.hs["bin"] / "flatpak"
        flatpak.write_text(flatpak.read_text(encoding="utf-8") + (
            f"import pathlib\nif sys.argv[1] == 'uninstall': pathlib.Path({str(self.hs['log'])!r}).open('a').write("
            "'flatpak ' + ' '.join(sys.argv[1:]) + '\\n')\n"), encoding="utf-8")
        for patch in (
            mock.patch.dict(os.environ, {"FRAME_CONTROL_DATA_DIR": str(data_dir)}),
            mock.patch.object(frame_android, "ssh", side_effect=self.ssh),
            mock.patch.object(frame_android, "shortcut_tool", side_effect=self.shortcut_tool),
            mock.patch.object(server, "ensure_master"),
            mock.patch.object(server, "_active_device_id", return_value="dev-a"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        frame_existing.clear_scans()
        self.addCleanup(frame_existing.clear_scans)

    def track_process(self, pid):
        (self.proc / str(pid)).symlink_to(f'/proc/{pid}')

    def write(self, rel, text):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if text.startswith('#!'):
            path.chmod(0o755)
        return path

    def shortcut(self, appid, name, exe, options="", start_dir=None):
        return {"appid": appid, "name": name, "exe": f'"{exe}"', "start_dir": f'"{start_dir or Path(exe).parent}"',
                "launch_options": options}

    def ssh(self, cmd, input=None, timeout=120):
        self.commands.append(cmd)
        if input and '"delete": true' in input and self.before_delete:
            self.before_delete()
        if cmd == "python3 -":
            cmd = [sys.executable, "-"]
            self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf(self.rows))
            input = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
            input = input.replace('"/proc/self/mountinfo"', repr(str(self.mounts)))
            input = input.replace("PROC = '/proc'", f'PROC = {str(self.proc)!r}')
            input = input.replace('SYSTEM_PROGRAM_ROOTS = (', f'SYSTEM_PROGRAM_ROOTS = ({str(self.hs["bin"]) + "/"!r}, ')
            input = input.replace("cef = _cef_probe()", f"cef = {({**self.steam, 'shortcuts': self.rows})!r}")
        env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.hs['bin']}{os.pathsep}{os.environ['PATH']}"}
        r = subprocess.run(cmd, shell=isinstance(cmd, str), input=input, env=env, cwd="/", capture_output=True,
                           text=True, timeout=60)
        if r.returncode:
            raise frame_android.FrameError(r.stderr)
        if self.lose_reply and '"delete": true' in input:
            raise frame_android.FrameError('Connection closed')
        return r.stdout

    def shortcut_tool(self, *args, **_kwargs):
        if self.shortcut_error:
            raise frame_android.FrameError(self.shortcut_error)
        self.shortcuts_removed.append(args)
        return '{"removed":true}'

    def act(self, action, **body):
        if body.get('id') in self.refs:
            body.setdefault('import_ref', self.refs[body['id']])
        result = server.imported_action({"action": action, **body})
        for item in result.get('imported', []):
            self.refs[item['id']] = item.get('import_ref')
        return result

    def add(self, name):
        report = self.act("scan")
        item_id = next(c["id"] for c in report["candidates"] if c["name"] == name)
        self.act("import", scan_token=report["scan_token"], ids=[item_id])
        return item_id

    def saved(self):
        return [i["name"] for i in self.act("refresh")["items"]]

    def assert_refused(self, name, reason):
        item_id = self.add(name)
        before = snapshot_tree(self.home)
        plan = self.act("delete-preview", id=item_id)
        self.assertFalse(plan["can_delete"], plan)
        self.assertRegex(plan["reason"], reason)
        self.assertNotIn("token", plan)
        with self.assertRaises(server.Failure) as ctx:
            self.act("delete", id=item_id, token="0" * 64)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertEqual(self.shortcuts_removed, [])
        self.assertIn(name, self.saved())

    def test_preview_shows_what_goes_and_changes_nothing(self):
        prefix = self.write(f".local/share/Steam/steamapps/compatdata/{GAME}/pfx/save.dat", "s" * 300)
        item_id = self.add("Moon Lander")
        before = snapshot_tree(self.home)
        plan = self.act("delete-preview", id=item_id)
        self.assertTrue(plan["can_delete"], plan)
        folder, = plan["files"]
        self.assertEqual((folder["path"], folder["count"], folder["names"], folder["more"]),
                         ("~/Games/Moon Lander", 2, ["data", "moon.sh"], 0))
        self.assertGreater(folder["size"], 5000)
        self.assertEqual(plan["shortcut"], "Moon Lander")
        self.assertEqual(plan["data"], [{"path": f"~/.local/share/Steam/steamapps/compatdata/{GAME}", "size": 300}])
        self.assertEqual(snapshot_tree(self.home), before)
        self.assertTrue(prefix.exists())

    def test_delete_takes_the_folder_and_shortcut_and_keeps_saves(self):
        prefix = self.write(f".local/share/Steam/steamapps/compatdata/{GAME}/pfx/save.dat", "save")
        item_id = self.add("Moon Lander")
        before = snapshot_tree(self.home)
        plan = self.act("delete-preview", id=item_id)
        res = self.act("delete", id=item_id, token=plan["token"])
        self.assertIn("saves and app data are still there", res["message"])
        self.assertFalse(self.game.exists())
        self.assertTrue(prefix.exists())
        # Nothing outside the game's folder changed.
        self.assertEqual(snapshot_tree(self.home),
                         {k: v for k, v in before.items() if not k.startswith("Games/Moon Lander/")})
        (action, payload), = self.shortcuts_removed
        self.assertEqual(action, 'remove-imported')
        expected = json.loads(payload)
        self.assertEqual((expected['steam_account'], expected['appid'], expected['exe']),
                         (ACCOUNT, GAME, self.rows[0]['exe']))
        self.assertEqual(self.saved(), [])

    def test_delete_takes_saves_only_when_asked(self):
        prefix = self.write(f".local/share/Steam/steamapps/compatdata/{GAME}/pfx/save.dat", "save")
        other = self.write(".local/share/Steam/steamapps/compatdata/3200000999/pfx/save.dat", "other save")
        item_id = self.add("Moon Lander")
        plan = self.act("delete-preview", id=item_id)
        self.act("delete", id=item_id, token=plan["token"], delete_data=True)
        self.assertFalse(prefix.parents[1].exists())
        self.assertTrue(other.exists())

    def test_android_apps_and_their_lepton_data(self):
        lepton = self.write(".local/share/Steam/steamapps/compatdata/2800002222/data/save.db", "save")
        item_id = self.add("Quest Media Player")
        plan = self.act("delete-preview", id=item_id)
        self.assertEqual([f["path"] for f in plan["files"]], ["~/SideQuestApps/QuestMediaPlayer"])
        self.act("delete", id=item_id, token=plan["token"], delete_data=True)
        self.assertFalse(self.hs["ext_and_dir"].exists())
        self.assertFalse(lepton.exists())

        item_id = next(c["id"] for c in self.act("scan")["candidates"] if c.get("package") == "org.unlinked.reader")
        self.act("import", scan_token=self.act("scan")["scan_token"], ids=[item_id])
        plan = self.act("delete-preview", id=item_id)
        self.assertEqual([f["path"] for f in plan["files"]], ["~/Applications/Android/org.unlinked.reader"])
        self.assertIsNone(plan["shortcut"])
        self.act("delete", id=item_id, token=plan["token"])
        self.assertFalse((self.home / "Applications/Android/org.unlinked.reader").exists())
        self.assertTrue((self.home / "Applications/Android/org.fc.managed/app.apk").exists())

    def test_saves_that_another_app_uses_too_are_left_out(self):
        self.write(".local/share/Steam/steamapps/compatdata/2800001001/save.db", "of the managed app")
        (self.hs["ext_and_dir"] / "instance.id").write_text("2800001001", encoding="utf-8")
        plan = self.act("delete-preview", id=self.add("Quest Media Player"))
        self.assertEqual((plan["can_delete"], plan["data"]), (True, []))

    def test_saves_two_imported_apps_share_are_left_out(self):
        self.write(".local/share/Steam/steamapps/compatdata/2800002222/save.db", "of both")
        self.write("Applications/Android/org.unlinked.reader/instance.id", "2800002222")
        plan = self.act("delete-preview", id=self.add("Quest Media Player"))
        self.assertEqual((plan["can_delete"], plan["data"]), (True, []))

    def test_an_appimage_goes_alone(self):
        item_id = self.add("Heroic Games")
        plan = self.act("delete-preview", id=item_id)
        self.assertEqual([(f["path"], f["folder"]) for f in plan["files"]], [("~/Apps/Heroic/heroic.AppImage", False)])
        self.act("delete", id=item_id, token=plan["token"])
        self.assertFalse(self.hs["heroic"].exists())
        self.assertTrue((self.hs["heroic"].parent / "saves.txt").exists())

    def test_a_game_with_its_program_in_a_subfolder_goes_whole(self):
        exe = self.write("Games/Deep/bin/x64/deep", "#!/bin/sh\n")
        self.rows.append(self.shortcut(3200000300, "Deep", exe, start_dir=self.home / "Games/Deep"))
        plan = self.act("delete-preview", id=self.add("Deep"))
        self.assertEqual([f["path"] for f in plan["files"]], ["~/Games/Deep"])

    def test_flatpaks(self):
        (self.home / '.local/share/applications/firefox-dup.desktop').unlink()
        saves = self.write(".var/app/org.mozilla.firefox/profile", "bookmarks")
        item_id = self.add("Firefox")
        plan = self.act("delete-preview", id=item_id)
        self.assertEqual((plan["flatpak"], plan["files"], plan["shortcut"]), ("org.mozilla.firefox", [], "Firefox"))
        self.assertEqual([d["path"] for d in plan["data"]], ["~/.var/app/org.mozilla.firefox"])
        self.act("delete", id=item_id, token=plan["token"])
        self.assertIn("flatpak uninstall --user -y --noninteractive -- org.mozilla.firefox",
                      self.hs["log"].read_text(encoding="utf-8"))
        self.assertTrue(saves.exists())

    def test_devkit_never_dispatches_id_only_or_library_wide_removal(self):
        self.rows.append({**self.shortcut(3200000500, 'Other', self.home / 'devkit-game/Other/game'),
                          'devkit_gameid': 'Other'})
        self.assert_refused('Valve Client Build', 'Devkit')

    def mount_at(self, path):
        with self.mounts.open('a') as mounts:
            mounts.write('2 1 8:1 /Documents ' + str(path).replace(' ', r'\040') + ' rw - ext4 /dev/test rw\n')

    def test_mounted_root_is_not_a_game(self):
        self.mount_at(self.game)
        self.assert_refused('Moon Lander', 'mount')

    def check_blocked(self, item_id, reason):
        plan = self.act('delete-preview', id=item_id)
        self.assertFalse(plan['can_delete'], plan.get('files'))
        self.assertRegex(plan['reason'], reason)
        self.assertNotIn('token', plan)
        self.assertFalse(self.shortcuts_removed)

    def test_guard_unicode_mount(self):
        folder = self.game.rename(self.home / 'Games/Moon\u00a0Lander')
        self.rows[0] = self.shortcut(GAME, 'Moon Lander', folder / 'moon.sh')
        self.mount_at(folder)
        self.check_blocked(self.add('Moon Lander'), 'mount')

    def test_guard_other_android_package(self):
        prefix = '.local/share/Steam/steamapps/compatdata/2800002222/internal/data'
        apk = self.write(f'{prefix}/app/org.other.reader-1/base.apk', '')
        apk.write_bytes(make_test_apk('org.other.reader'))
        work = self.write(f'{prefix}/data/org.other.reader/files/work', 'personal')
        item_id = self.add('Quest Media Player')
        plan = self.act('delete-preview', id=item_id)
        self.assertEqual(plan['data'], [])
        self.act('delete', id=item_id, token=plan['token'], delete_data=True)
        self.assertTrue(apk.exists())
        self.assertEqual(work.read_text(), 'personal')

    def test_guard_unreadable_android_package(self):
        apk = self.write('.local/share/Steam/steamapps/compatdata/2800002222/internal/data/app/Unknown/base.apk', 'bad')
        plan = self.act('delete-preview', id=self.add('Quest Media Player'))
        self.assertEqual(plan['data'], [])
        self.assertTrue(apk.exists())

    def test_guard_linked_prefix(self):
        root = self.home / '.local/share/Steam/steamapps/compatdata'
        save = self.write(root / str(GAME) / 'pfx/save', 'shared')
        item_id = self.add('Moon Lander')
        other = root / '3200000999'
        other.symlink_to(save.parents[1])
        with self.subTest('whole prefix'):
            self.assertEqual(self.act('delete-preview', id=item_id)['data'], [])
        other.unlink()
        other.mkdir()
        (other / 'pfx').symlink_to(save.parent)
        with self.subTest('nested prefix'):
            self.assertEqual(self.act('delete-preview', id=item_id)['data'], [])

    def test_guard_new_prefix_link_at_dispatch(self):
        save = self.write(f'.local/share/Steam/steamapps/compatdata/{GAME}/pfx/save', 'shared')
        item_id = self.add('Moon Lander')
        plan = self.act('delete-preview', id=item_id)
        self.assertEqual(len(plan['data']), 1)
        alias = save.parents[2] / '3200000999'
        self.before_delete = lambda: alias.symlink_to(save.parents[1])
        with self.assertRaisesRegex(server.Failure, 'changed'):
            self.act('delete', id=item_id, token=plan['token'], delete_data=True)
        self.assertEqual((alias / 'pfx/save').read_text(), 'shared')
        self.assertTrue(self.game.exists())
        self.assertFalse(self.shortcuts_removed)

    def test_guard_replaced_desktop(self):
        item_id = self.add('Local Native Tool')
        other = self.write('Apps/Other/other', '#!/bin/sh\n')
        self.write('.local/share/applications/local-tool.desktop',
                   f'[Desktop Entry]\nType=Application\nName=Other\nExec={other}\n')
        self.check_blocked(item_id, 'import again')

    def test_guard_legacy_desktop(self):
        item_id = self.add('Local Native Tool')
        store = frame_existing._load_store()
        bucket, = store['targets'].values()
        bucket['items'][0].pop('desktop_identity')
        frame_existing._save_store(store)
        self.check_blocked(item_id, 'import again')

    def test_guard_missing_apk(self):
        report = self.act('scan')
        item_id = next(row['id'] for row in report['candidates'] if row.get('package') == 'org.unlinked.reader')
        self.act('import', scan_token=report['scan_token'], ids=[item_id])
        folder = self.home / 'Applications/Android/org.unlinked.reader'
        folder.rename(self.home / 'saved-app')
        self.write(folder / 'notes', 'personal')
        self.check_blocked(item_id, 'package')

    def test_guard_nested_portable_app(self):
        tool = self.write('Apps/Tools/tools.sh', '#!/bin/sh\n')
        self.rows.append(self.shortcut(3200000600, 'Tools', tool))
        self.write('Apps/Tools/Other/Reader.AppImage', 'another app')
        self.write('Apps/Tools/Other/bookmarks', 'personal')
        self.check_blocked(self.add('Tools'), 'another app')

    def test_guard_launcher_arguments(self):
        item_id = self.add('Moon Lander')
        self.rows.append(self.shortcut(3200000501, 'Editor', '/usr/bin/editor',
                                       options='"Moon Lander/data/levels.bin"', start_dir=self.game.parent))
        with self.subTest('relative'):
            self.check_blocked(item_id, 'Editor in Steam also uses')
        self.rows.pop()
        alias = self.home / 'Games/Levels'
        alias.symlink_to(self.game / 'data')
        config = self.home / '.local/share/Steam/userdata/222222/config'
        config.mkdir(parents=True)
        (config / 'shortcuts.vdf').write_bytes(build_shortcuts_vdf([
            self.shortcut(3200000502, 'Viewer', '/usr/bin/viewer', options=f'"{alias}/levels.bin"')]))
        with self.subTest('other account alias'):
            self.check_blocked(item_id, 'Viewer in Steam also uses')

    def test_guard_nested_desktop(self):
        self.write('.local/share/applications/wine/Programs/Reader.desktop',
                   f'[Desktop Entry]\nType=Application\nName=Reader\nExec={self.home}/Apps/LocalTool/tool document\n')
        self.check_blocked(self.add('Local Native Tool'), 'Reader also uses')

    def test_guard_incomplete_desktop_tree(self):
        item_id = self.add('Moon Lander')
        (self.home / '.local/share/applications/linked').symlink_to(self.game)
        self.check_blocked(item_id, 'desktop entries')

    def test_guard_desktop_file_dependency(self):
        entry = self.home / '.local/share/applications/local-tool.desktop'
        self.rows.append(self.shortcut(3200000503, 'Opener', '/usr/bin/gio', options=f'launch "{entry}"'))
        self.check_blocked(self.add('Local Native Tool'), 'Opener in Steam also uses')

    def test_guard_quoted_flatpak(self):
        (self.home / '.local/share/applications/firefox-dup.desktop').unlink()
        self.rows.append({**self.rows[3], 'appid': 3200000700, 'name': 'Films',
                          'launch_options': 'run "org.mozilla.firefox" https://films.example'})
        self.check_blocked(self.add('Firefox'), 'Films in Steam also uses')

    def test_guard_open_mapping(self):
        item_id = self.add('Moon Lander')
        program = '''import mmap, os, sys
with open(os.environ['LEVEL'], 'r+b') as stream:
    mapping = mmap.mmap(stream.fileno(), 0)
os.closerange(3, 1024)
print('ready', flush=True)
sys.stdin.read()
'''
        with subprocess.Popen([sys.executable, '-c', program], cwd=self.home, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True,
                              env={**os.environ, 'LEVEL': str(self.game / 'data/levels.bin')}) as child:
            self.track_process(child.pid)
            self.assertEqual(child.stdout.readline().strip(), 'ready')
            self.check_blocked(item_id, 'in use')

    def test_bind_mount_added_before_dispatch_survives(self):
        item_id = self.add('Moon Lander')
        plan = self.act('delete-preview', id=item_id)
        self.before_delete = lambda: self.mount_at(self.game / 'data')
        with self.assertRaisesRegex(server.Failure, 'changed'):
            self.act('delete', id=item_id, token=plan['token'])
        self.assertTrue((self.game / 'data/levels.bin').exists())

    def check_new_dependency(self, change, reason, name='Moon Lander'):
        item_id = self.add(name)
        plan = self.act('delete-preview', id=item_id)
        self.assertTrue(plan['can_delete'], plan)
        self.before_delete = change
        with self.assertRaises(server.Failure):
            self.act('delete', id=item_id, token=plan['token'])
        self.check_blocked(item_id, reason)
        self.assertIn(name, self.saved())
        self.act('remove', id=item_id)
        self.assertNotIn(name, self.saved())
        self.assertFalse(self.shortcuts_removed)

    def test_revision_reused_desktop_id(self):
        item_id = self.add('Local Native Tool')
        original = self.refs[item_id]
        self.act('remove', id=item_id)
        entry = self.home / '.local/share/applications/local-tool.desktop'
        entry.write_text(entry.read_text().replace('Local Native Tool', 'Other'))
        program = self.write('Apps/LocalTool/tool', '#!/bin/sh\necho other\n')
        self.assertEqual(self.add('Other'), item_id)
        for stale in (original, None):
            denied = self.act('delete-preview', id=item_id, import_ref=stale)
            self.assertFalse(denied['can_delete'], denied)
        with self.assertRaises(server.Failure):
            self.act('remove', id=item_id, import_ref=original)
        self.assertTrue(program.exists())
        self.assertEqual(self.saved(), ['Other'])

    def test_revision_identical_reimport_invalidates_token(self):
        item_id = self.add('Moon Lander')
        original = self.refs[item_id]
        token = self.act('delete-preview', id=item_id)['token']
        self.act('remove', id=item_id)
        self.assertEqual(self.add('Moon Lander'), item_id)
        for stale in (original, self.refs[item_id], None):
            with self.assertRaises(server.Failure):
                self.act('delete', id=item_id, token=token, import_ref=stale)
        self.assertTrue(self.game.exists())

    def test_revision_delayed_success_preserves_replacement(self):
        item_id = self.add('Local Native Tool')
        token = self.act('delete-preview', id=item_id)['token']

        def delayed(cmd, input, timeout):
            result = self.ssh(cmd, input, timeout)
            if '"delete": true' in input:
                self.act('remove', id=item_id)
                program = self.write('Apps/New/new', '#!/bin/sh\necho new\n')
                self.write('.local/share/applications/local-tool.desktop',
                           f'[Desktop Entry]\nType=Application\nName=New\nExec={program}\n')
                self.assertEqual(self.add('New'), item_id)
            return result

        frame_android.ssh.side_effect = delayed
        self.act('delete', id=item_id, token=token)
        self.assertEqual(self.saved(), ['New'])
        self.assertTrue((self.home / 'Apps/New/new').exists())

    def test_revision_reimport_during_confirmation(self):
        item_id = self.add('Moon Lander')
        token = self.act('delete-preview', id=item_id)['token']

        def delayed(cmd, input, timeout):
            result = self.ssh(cmd, input, timeout)
            if '"delete": false' in input:
                self.act('remove', id=item_id)
                self.assertEqual(self.add('Moon Lander'), item_id)
            return result

        frame_android.ssh.side_effect = delayed
        with self.assertRaisesRegex(server.Failure, 'changed'):
            self.act('delete', id=item_id, token=token)
        self.assertTrue(self.game.exists())
        self.assertFalse(self.shortcuts_removed)

    def test_revision_browser_shortcut_repurposed(self):
        browser = self.write('Apps/Chrome/chrome', 'browser')
        row = self.shortcut(3200000503, 'Calendar', browser, '--profile-directory=Default --app-id=abcd')
        self.rows.append(row)
        item_id = self.add('Calendar')
        self.check_blocked(item_id, 'opens something')
        row.update(name='Chrome', launch_options='')
        self.check_blocked(item_id, 'shortcut changed')
        self.assertTrue(browser.exists())

    def test_revision_nested_relocated_prefix(self):
        root = self.home / '.local/share/Steam/steamapps/compatdata'
        save = self.write(root / str(GAME) / 'pfx/drive_c/users/steamuser/Documents/save', 'shared')
        other = self.home / 'OtherLibrary/Editor/pfx'
        other.mkdir(parents=True)
        (other / 'drive_c').symlink_to(root / str(GAME) / 'pfx/drive_c')
        alias = root / '3200000999/pfx'
        alias.parent.mkdir()
        item_id = self.add('Moon Lander')
        token = self.act('delete-preview', id=item_id)['token']
        self.before_delete = lambda: alias.symlink_to(other)
        with self.assertRaises(server.Failure):
            self.act('delete', id=item_id, token=token, delete_data=True)
        self.before_delete = None
        self.check_withheld(item_id, save)
        self.assertTrue(save.samefile(alias / 'drive_c/users/steamuser/Documents/save'))

    def test_revision_profile_points_inside_app(self):
        save = self.write(self.game / 'data/Editor/save.dat', 'shared')
        alias = self.home / '.local/share/Steam/steamapps/compatdata/3200000999/pfx/drive_c/users/steamuser/Documents'
        alias.parent.mkdir(parents=True)
        self.check_new_dependency(lambda: alias.symlink_to(self.game / 'data'), 'profile')
        self.assertTrue(save.samefile(alias / 'Editor/save.dat'))

    def test_revision_unmanaged_linked_instance(self):
        root = self.home / 'Applications/Android'
        reader = root / 'org.unlinked.reader'
        shutil.copyfile(ROOT / 'frame/android/lepton-app.sh', reader / 'launch.sh')
        (reader / 'instance.id').symlink_to(self.write(root / 'shared.id', '2800002222'))
        save = self.write('.local/share/Steam/steamapps/compatdata/2800002222/internal/data/media/0/Documents/reading', 'keep')
        self.check_withheld(self.add('Quest Media Player'), save)

    def test_revision_running_prior_android_instance(self):
        instance = self.write('Applications/Android/org.unlinked.reader/instance.id', '2800001009')
        scan = self.act('scan')
        item_id = next(row['id'] for row in scan['candidates'] if row.get('package') == 'org.unlinked.reader')
        self.act('import', scan_token=scan['scan_token'], ids=[item_id])
        (self.hs['bin'] / 'podman').write_text('#!/bin/sh\necho lepton-steamlaunch-2800001009\n')
        self.check_blocked(item_id, 'running')
        instance.write_text('2800001010')
        self.check_blocked(item_id, 'running')
        self.assertTrue((instance.parent / 'app.apk').exists())

    def test_revision_dotdot_after_link(self):
        alias = self.home / 'Levels'
        alias.symlink_to(self.game / 'data')
        viewer = self.shortcut(3200000999, 'Viewer', 'ls', start_dir=alias / '..')
        self.check_new_dependency(lambda: self.rows.append(viewer), 'Viewer in Steam also uses')

    def test_revision_intermediate_link(self):
        alias = self.home / 'Viewer'
        (self.game / 'view').symlink_to(self.home / 'Games/Keep Me')
        alias.symlink_to(self.game / 'view')
        viewer = self.shortcut(3200000999, 'Viewer', 'ls', start_dir=alias)
        self.check_new_dependency(lambda: self.rows.append(viewer), 'Viewer in Steam also uses')

    def test_revision_script_dependency(self):
        script = self.write('Games/Viewer/view.sh', '#!/bin/sh\nexec cat "$HOME/Games/Moon Lander/data/levels.bin"\n')
        viewer = self.shortcut(3200000999, 'Viewer', script)
        self.check_new_dependency(lambda: self.rows.append(viewer), 'Viewer in Steam also uses')
        self.assertEqual(subprocess.check_output([script], env={'HOME': str(self.home)}), b'x' * 5000)

    def test_revision_opaque_script_and_bundled_launcher(self):
        launcher = self.home / 'Applications/Android/org.fc.managed/launch.sh'
        shutil.copyfile(frame_android.LAUNCHER, launcher)
        self.rows.append(self.shortcut(3100000001, 'Managed', launcher))
        script = self.write('Games/Viewer/view.sh', '#!/bin/sh\necho viewer\n')
        self.rows.append(self.shortcut(3200000999, 'Viewer', script))
        self.check_new_dependency(lambda: script.write_text('#!/bin/sh\nexec cat "$UNRESOLVED"\n'), 'launcher script')

    def test_revision_devkit_argument(self):
        folder = self.home / 'devkit-game/Editor'
        folder.mkdir()
        shutil.copy('/usr/bin/cat', folder / 'cat')
        self.write('devkit-game/Editor-settings.json', '{"compat_tool":"native"}')
        argv = ['./cat', str(self.game / 'data/levels.bin')]
        self.check_new_dependency(lambda: self.write('devkit-game/Editor-argv.json', json.dumps(argv)), 'Editor')
        self.assertEqual(subprocess.check_output(argv, cwd=folder), b'x' * 5000)

    def test_revision_attached_option(self):
        (self.home / 'Levels').symlink_to(self.game / 'data')
        self.write(self.game / 'data/patterns', 'hello')
        viewer = self.shortcut(3200000999, 'Filter', '/usr/bin/grep', '-fLevels/patterns', self.home)
        self.check_new_dependency(lambda: self.rows.append(viewer), 'Filter in Steam also uses')

    def test_revision_ordinary_flags(self):
        self.rows.append(self.shortcut(3200000999, 'Count', '/usr/bin/wc', '-c other.txt', self.home / 'Games/Keep Me'))
        self.rows.append(self.shortcut(3200000998, 'Editor', '/usr/bin/editor', '-console'))
        self.write('Desktop/Editor.desktop', '[Desktop Entry]\nType=Application\nName=Editor\nExec=flatpak run --command=editor org.example.Editor\n')
        item_id = self.add('Moon Lander')
        plan = self.act('delete-preview', id=item_id)
        self.assertTrue(plan['can_delete'], plan)
        self.act('delete', id=item_id, token=plan['token'])
        self.assertTrue((self.home / 'Games/Keep Me/other.txt').exists())

    def test_revision_nested_zip_application(self):
        saved = self.write(self.game / 'Reader/bookmarks', 'work')

        def package():
            with zipfile.ZipFile(saved.parent / 'reader.pyz', 'w') as archive:
                archive.writestr('__main__.py', "print(open('bookmarks').read())")

        self.check_new_dependency(package, 'another app')
        self.assertEqual(subprocess.check_output([sys.executable, 'reader.pyz'], cwd=saved.parent), b'work\n')

    def test_revision_running_relative_interpreter(self):
        self.check_running_interpreter('./moon.py')

    def test_ownership_running_absolute_alias(self):
        alias = self.home / 'play.py'
        alias.symlink_to(self.game / 'moon.py')
        self.check_running_interpreter(alias)

    def check_running_interpreter(self, command, cwd=None, flags=''):
        (self.game / 'moon.sh').unlink()
        program = self.write(self.game / 'moon.py', f'#!/usr/bin/python3{flags}\nimport os\nos.chdir(os.environ["HOME"])\nprint("ready", flush=True)\ninput()\n')
        self.rows[0] = self.shortcut(GAME, 'Moon Lander', program)
        with subprocess.Popen([command], cwd=cwd or self.game, env={'HOME': str(self.home)},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                self.assertEqual(child.stdout.readline(), b'ready\n')
                self.check_new_dependency(lambda: self.track_process(child.pid), 'in use')
                self.assertIsNone(child.poll())
                self.assertTrue(program.exists())
            finally:
                child.communicate(b'done\n')

    def test_ownership_relocated_android(self):
        save = self.write('.local/share/Steam/steamapps/compatdata/2800002222/internal/data/media/0/Documents/reading', 'keep')
        item_id = self.add('Quest Media Player')
        plan = self.act('delete-preview', id=item_id)
        self.assertTrue(plan['data'])
        reader = self.home / 'Applications/Android/org.unlinked.reader'

        def relocate():
            shutil.copyfile(frame_android.LAUNCHER, reader / 'launch.sh')
            self.write(reader / 'instance.id', '2800002222')
            reader.symlink_to(reader.rename(self.home / 'Reader'))

        self.before_delete = relocate
        with self.assertRaises(server.Failure):
            self.act('delete', id=item_id, token=plan['token'], delete_data=True)
        self.before_delete = None
        self.check_withheld(item_id, save)
        self.assertTrue((reader / 'launch.sh').exists())

    def test_ownership_stale_android_instance(self):
        player = self.hs['ext_and_dir']
        item_id = self.add('Quest Media Player')
        root = '.local/share/Steam/steamapps/compatdata'
        stale = self.write(f'{root}/2800002222/data/reading', 'keep')
        live = self.write(f'{root}/2800003333/data/reading', 'work')
        self.write(player / 'run-lepton.sh', '#!/bin/sh\nexport SteamAppId=2800003333\n'
                   f'export STEAM_COMPAT_DATA_PATH="$HOME/{root}/2800003333"\nexec lepton -- "$PWD/app.apk"\n')
        podman = self.hs['bin'] / 'podman'
        podman.write_text('#!/bin/sh\necho lepton-steamlaunch-2800003333\n')
        self.check_blocked(item_id, 'running|Lepton')
        podman.write_text('#!/bin/sh\n')
        self.check_withheld(item_id, stale)
        self.assertEqual(live.read_text(), 'work')

    def test_ownership_unknown_android_claimants(self):
        save = self.write('.local/share/Steam/steamapps/compatdata/2800002222/data/reading', 'keep')
        item_id = self.add('Quest Media Player')
        link = self.home / 'Applications/Android/org.escape.link'
        link.symlink_to(self.home.parent / 'outside')
        self.assertEqual(self.act('delete-preview', id=item_id)['data'], [])
        link.unlink()
        self.write(self.hs['ext_and_dir'] / 'run-lepton.sh', '#!/bin/sh\nexec lepton -- "$PWD/app.apk"\n')
        self.check_withheld(item_id, save)

    def test_ownership_nested_python_app(self):
        saved = self.write(self.game / 'Reader/bookmarks', 'personal')
        self.check_new_dependency(lambda: self.write(saved.parent / '__main__.py', "print(open('bookmarks').read())"),
                                  'another app')
        self.assertEqual(subprocess.check_output([sys.executable, '.'], cwd=saved.parent), b'personal\n')

    def test_ownership_shell_input(self):
        script = self.write('Games/Viewer/view.sh', 'echo viewer\n')
        self.rows.append(self.shortcut(3200000999, 'Viewer', '/bin/sh', 'view.sh', script.parent))
        self.check_new_dependency(lambda: script.write_text('#!/bin/sh\nexec cat "$HOME/Games/Moon Lander/data/levels.bin"\n'),
                                  'Viewer in Steam also uses')
        self.assertEqual(subprocess.check_output(['/bin/sh', 'view.sh'], cwd=script.parent,
                                                 env={'HOME': str(self.home)}), b'x' * 5000)

    def test_ownership_grouped_option(self):
        (self.home / 'Levels').symlink_to(self.game / 'data')
        self.write(self.game / 'data/patterns', 'hello')
        viewer = self.shortcut(3200000999, 'Filter', '/usr/bin/grep', '-ifLevels/patterns', self.home)
        self.check_new_dependency(lambda: self.rows.append(viewer), 'Filter in Steam also uses')
        self.assertEqual(subprocess.check_output(['grep', '-ifLevels/patterns'], cwd=self.home, input=b'HELLO\n'), b'HELLO\n')

    def test_ownership_flatpak_script(self):
        (self.home / '.local/share/applications/firefox-dup.desktop').unlink()
        films = self.write('Games/Films/films.sh', '#!/bin/sh\nexec flatpak run org.videolan.VLC\n')
        self.rows.append(self.shortcut(3200000999, 'Films', films))
        self.check_new_dependency(lambda: films.write_text('#!/bin/sh\nexec flatpak run org.mozilla.firefox https://films.example\n'),
                                  'also uses', 'Firefox')
        self.assertNotIn('uninstall', self.hs['log'].read_text() if self.hs['log'].exists() else '')

    def test_ownership_desktop_shell_input(self):
        script = self.write('Games/Viewer/view', 'cat "$HOME/Games/Moon Lander/data/levels.bin"\n')
        entry = f'[Desktop Entry]\nType=Application\nName=Viewer\nPath={script.parent}\nExec=env sh view\n'
        self.check_new_dependency(lambda: self.write('Desktop/Viewer.desktop', entry), 'Viewer also uses')

    def test_ownership_opaque_interpreter(self):
        script = self.write('Games/Viewer/view.py', "print(open('../Moon Lander/data/levels.bin').read())")
        viewer = self.shortcut(3200000999, 'Viewer', sys.executable, script.name, script.parent)
        self.check_new_dependency(lambda: self.rows.append(viewer), 'launcher arguments')

    def test_ownership_relocated_devkit(self):
        root = self.home / 'devkit-game'
        folder = root / 'Editor'
        folder.mkdir()
        shutil.copy('/usr/bin/cat', folder / 'cat')
        argv = ['./cat', str(self.game / 'data/levels.bin')]

        def relocate():
            self.write(root / 'Editor-settings.json', '{"compat_tool":"native"}')
            self.write(root / 'Editor-argv.json', json.dumps(argv))
            root.symlink_to(root.rename(self.home / 'Elsewhere'))

        self.check_new_dependency(relocate, 'Devkit')
        self.assertEqual(subprocess.check_output(argv, cwd=folder), b'x' * 5000)

    def test_claim_running_relative_alias(self):
        (self.home / 'play.py').symlink_to(self.game / 'moon.py')
        self.check_running_interpreter('./play.py', self.home)

    def test_boundary_running_alias_after_interpreter_flag(self):
        (self.game.parent / 'play.py').symlink_to(self.game / 'moon.py')
        self.check_running_interpreter('./play.py', self.game.parent, ' -u')

    def test_boundary_wine_documents(self):
        saved = self.write(self.game / 'data/Editor/saved.txt', 'personal')
        profile = self.home / 'OtherLibrary/Editor'
        documents = profile / 'drive_c/users/steamuser/Documents'
        documents.parent.mkdir(parents=True)
        self.rows.append(self.shortcut(3200000999, 'Editor', '/usr/bin/cat', f'WINEPREFIX="{profile}" %command%'))
        self.check_new_dependency(lambda: documents.symlink_to(self.game / 'data'), 'profile')
        self.assertTrue(saved.samefile(documents / 'Editor/saved.txt'))

    def test_boundary_linked_lepton_invocation(self):
        android = self.home / 'Applications/Android'
        reader = (android / 'org.unlinked.reader').rename(self.home / 'SideQuestApps/Reader')
        launcher = reader / 'launch.sh'
        launcher.unlink(missing_ok=True)
        launcher.symlink_to(android / 'org.fc.managed/launch.sh')
        self.write(reader / 'instance.id', '2800002222')
        self.rows.append(self.shortcut(3200000999, 'Reader', '/usr/bin/env', './launch.sh', reader))
        save = self.write('.local/share/Steam/steamapps/compatdata/2800002222/internal/data/media/0/Documents/reading', 'bookmarks')
        self.check_withheld(self.add('Quest Media Player'), save)
        self.assertEqual(save.read_text(), 'bookmarks')

    def test_boundary_desktop_document(self):
        document = self.write(self.game / 'data/Editor/writing.txt', 'personal')
        link = f'[Desktop Entry]\nType=Link\nName=Draft\nURL={document.as_uri()}\n'
        self.check_new_dependency(lambda: self.write('Desktop/Draft.desktop', link), 'Draft also uses')
        self.assertEqual(document.read_text(), 'personal')
        self.assertNotIn('Draft', [row['name'] for row in self.act('scan')['candidates']])

    def test_boundary_normalized_shortcut_name(self):
        self.rows[0]['name'] += ' '
        item_id = self.add('Moon Lander')
        self.check_blocked(item_id, 'shortcut')
        self.act('remove', id=item_id)
        self.assertTrue((self.game / 'moon.sh').is_file())
        self.assertFalse(self.shortcuts_removed)

    def test_claim_redirected_documents(self):
        save = self.write(self.game / 'data/Editor/saved.txt', 'personal')
        profile = self.home / 'OtherLibrary/Editor'
        documents = profile / 'pfx/drive_c/users/steamuser/Documents'
        documents.parent.mkdir(parents=True)
        options = f'STEAM_COMPAT_DATA_PATH="{profile}" %command%'
        self.rows.append(self.shortcut(3200000999, 'Editor', '/usr/bin/cat', options))
        self.check_new_dependency(lambda: documents.symlink_to(self.game / 'data'), 'profile')
        self.assertTrue(save.samefile(documents / 'Editor/saved.txt'))

    def check_reader_claim(self, destination, via_bash):
        reader = (self.home / 'Applications/Android/org.unlinked.reader').rename(self.home / destination)
        launcher = reader / 'launch.sh'
        shutil.copy(frame_android.LAUNCHER, launcher)
        self.write(reader / 'instance.id', '2800002222')
        if via_bash:
            self.rows.append(self.shortcut(3200000999, 'Reader', '/bin/bash', 'launch.sh', reader))
        save = self.write('.local/share/Steam/steamapps/compatdata/2800002222/internal/data/media/0/Documents/reading', 'keep')
        self.check_withheld(self.add('Quest Media Player'), save)
        self.assertTrue(launcher.exists())

    def test_claim_indirect_lepton(self):
        self.check_reader_claim('SideQuestApps/Reader', True)

    def test_claim_hidden_android(self):
        self.check_reader_claim('Applications/Android/.reader', False)

    def flatpak_with_data(self):
        (self.home / '.local/share/applications/firefox-dup.desktop').unlink()
        flatpak = self.hs['bin'] / 'flatpak'
        flatpak.write_text(f'''#!{sys.executable}
import pathlib, sys
removed = pathlib.Path.home() / 'removed'
if sys.argv[1] == 'list' and not removed.exists():
    print('org.mozilla.firefox\\tFirefox\\t130.0\\tuser')
if sys.argv[1] == 'uninstall':
    removed.touch()
''')
        return self.write('.var/app/org.mozilla.firefox/notes', 'old')

    def test_claim_free_flatpak_data(self):
        notes = self.flatpak_with_data()
        item_id = self.add('Firefox')
        plan = self.act('delete-preview', id=item_id)
        self.act('delete', id=item_id, token=plan['token'], delete_data=True)
        self.assertFalse(notes.exists())
        self.assertEqual(self.saved(), [])

    def test_claim_profile_link_during_flatpak_uninstall(self):
        notes = self.flatpak_with_data()
        with (self.hs['bin'] / 'flatpak').open('a') as stub:
            stub.write("    (removed.parent / '.var/app/linked').symlink_to(removed.parent / '.var/app/org.mozilla.firefox')\n")
        item_id = self.add('Firefox')
        plan = self.act('delete-preview', id=item_id)
        with self.assertRaisesRegex(server.Failure, 'Could not delete all.*profile'):
            self.act('delete', id=item_id, token=plan['token'], delete_data=True)
        self.assertEqual(notes.read_text(), 'old')
        self.assertFalse(self.shortcuts_removed)
        self.assertIn('Firefox', self.saved())

    def test_claim_unverified_flatpak_uninstall(self):
        notes = self.flatpak_with_data()
        with (self.hs['bin'] / 'flatpak').open('a') as stub:
            stub.write("if sys.argv[1] == 'list' and removed.exists(): sys.exit(1)\n")
        item_id = self.add('Firefox')
        plan = self.act('delete-preview', id=item_id)
        with self.assertRaisesRegex(server.Failure, 'Could not delete all'):
            self.act('delete', id=item_id, token=plan['token'], delete_data=True)
        self.assertEqual(notes.read_text(), 'old')
        self.assertFalse(self.shortcuts_removed)

    def test_claim_writer_during_flatpak_uninstall(self):
        notes = self.flatpak_with_data()
        writer = '''import socket, sys
with socket.socket(socket.AF_UNIX) as server:
    server.bind('notify')
    server.listen()
    print('ready', flush=True)
    connection, _ = server.accept()
    with open('.var/app/org.mozilla.firefox/notes', 'a') as output:
        connection.sendall(b'ok')
        output.write(sys.stdin.read())
'''
        with (self.hs['bin'] / 'flatpak').open('a') as stub:
            stub.write('''
if sys.argv[1] == 'uninstall':
    import socket
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect(str(pathlib.Path.home() / 'notify'))
        assert client.recv(2) == b'ok'
''')
        with subprocess.Popen([sys.executable, '-c', writer], cwd=self.home, text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            try:
                self.assertEqual(child.stdout.readline(), 'ready\n')
                self.track_process(child.pid)
                item_id = self.add('Firefox')
                plan = self.act('delete-preview', id=item_id)
                self.assertTrue(plan['data'])
                with self.assertRaisesRegex(server.Failure, 'Could not delete all.*in use'):
                    self.act('delete', id=item_id, token=plan['token'], delete_data=True)
                child.communicate('new', timeout=5)
                self.assertEqual(notes.read_text(), 'oldnew')
                self.assertFalse(self.shortcuts_removed)
                self.assertIn('Firefox', self.saved())
            finally:
                if child.poll() is None:
                    child.kill()

    def check_viewer_wrapper(self, wrapper):
        script = self.write('Games/Viewer/view.sh', '#!/bin/sh\nexec cat "$HOME/Games/Moon Lander/data/levels.bin"\n')
        if wrapper != 'script':
            viewer = self.shortcut(3200000999, 'Viewer', '/usr/bin/' + wrapper, './view.sh', script.parent)
        else:
            viewer = self.shortcut(3200000999, 'Viewer', self.write(script.parent / 'play.sh', '#!/bin/sh\nexec ./view.sh\n'))
        self.check_new_dependency(lambda: self.rows.append(viewer), 'Viewer in Steam also uses|launcher')
        command = ['/usr/bin/' + wrapper, './view.sh'] if wrapper != 'script' else ['./play.sh']
        self.assertEqual(subprocess.check_output(command, cwd=script.parent, env={'HOME': str(self.home)}), b'x' * 5000)

    def test_claim_env_wrapper(self):
        self.check_viewer_wrapper('env')

    def test_boundary_nice_wrapper(self):
        self.check_viewer_wrapper('nice')

    def test_boundary_external_launcher(self):
        viewer = self.write(self.home.parent / 'outside/view.sh', '#!/bin/sh\nexec cat "$HOME/Games/Moon Lander/data/levels.bin"\n')
        self.check_new_dependency(lambda: self.rows.append(self.shortcut(3200000999, 'Viewer', viewer)), 'launcher')
        self.assertEqual(subprocess.check_output([viewer], env={'HOME': str(self.home)}), b'x' * 5000)

    def test_claim_script_wrapper(self):
        self.check_viewer_wrapper('script')

    def test_claim_direct_python(self):
        viewer = self.write('Games/Viewer/view.py', '#!/usr/bin/python3\nfrom pathlib import Path\n'
                            'print((Path.home() / "Games/Moon Lander/data/levels.bin").read_text())\n')
        self.check_new_dependency(lambda: self.rows.append(self.shortcut(3200000999, 'Viewer', viewer)), 'launcher')
        self.assertEqual(subprocess.check_output([viewer], env={'HOME': str(self.home)}), b'x' * 5000 + b'\n')

    def test_claim_nested_node_package(self):
        saved = self.write(self.game / 'Reader/bookmarks', 'personal')
        self.write(saved.parent / 'reader.js', "console.log(require('fs').readFileSync('bookmarks','utf8'))")
        package = json.dumps({'name': 'reader', 'main': 'reader.js', 'scripts': {'start': 'node .'}})
        self.check_new_dependency(lambda: self.write(saved.parent / 'package.json', package), 'another app')
        self.assertEqual(subprocess.check_output(['node', '.'], cwd=saved.parent), b'personal\n')

    def test_exclusive_bind_source(self):
        alias = self.home / 'Games/Editor/data'
        alias.mkdir(parents=True)
        self.rows.append(self.shortcut(3200000999, 'Editor', '/usr/bin/cat', f'"{alias}/levels.bin"'))

        def bind():
            source = str(self.game / 'data').replace(' ', r'\040')
            with self.mounts.open('a') as mounts:
                mounts.write(f'2 1 8:1 {source} {alias} rw - ext4 /dev/test rw\n')

        self.check_new_dependency(bind, 'mount')
        self.assertTrue((self.game / 'data/levels.bin').exists())

    def test_exclusive_android_shortcut_requires_live_apk(self):
        folder = self.hs['ext_and_dir']
        item_id = self.add('Quest Media Player')
        plan = self.act('delete-preview', id=item_id)
        folder.rename(self.home / 'saved-app')
        self.write(folder / 'run-lepton.sh', '#!/bin/sh\necho replacement\n')
        notes = self.write(folder / 'notes', 'personal')
        self.check_blocked(item_id, 'package')
        with self.assertRaises(server.Failure):
            self.act('delete', id=item_id, token=plan['token'])
        self.assertEqual(notes.read_text(), 'personal')

    def check_withheld(self, item_id, save):
        plan = self.act('delete-preview', id=item_id)
        self.assertTrue(plan['can_delete'], plan)
        self.act('delete', id=item_id, token=plan['token'], delete_data=True)
        self.assertTrue(save.is_file(), plan['data'])
        self.assertEqual(plan['data'], [])

    def test_exclusive_android_instance_drift(self):
        item_id = self.add('Quest Media Player')
        (self.hs['ext_and_dir'] / 'instance.id').write_text('3200000999')
        save = self.write('.local/share/Steam/steamapps/compatdata/3200000999/pfx/drive_c/game/save', 'keep')
        self.check_withheld(item_id, save)

    def test_exclusive_android_instance_is_not_a_proton_prefix(self):
        save = self.write('.local/share/Steam/steamapps/compatdata/2800002222/pfx/drive_c/game/save', 'keep')
        self.check_withheld(self.add('Quest Media Player'), save)

    def test_exclusive_managed_launcher_conflicts_with_metadata(self):
        folder = self.home / 'Applications/Android/org.fc.managed'
        shutil.copyfile(ROOT / 'frame/android/lepton-app.sh', folder / 'launch.sh')
        (folder / 'instance.id').write_text(str(GAME))
        save = self.write(f'.local/share/Steam/steamapps/compatdata/{GAME}/internal/data/media/0/Documents/work', 'keep')
        self.check_withheld(self.add('Moon Lander'), save)

    def test_exclusive_unreadable_managed_instance(self):
        (self.home / 'Applications/Android/org.fc.managed/instance.id').unlink()
        save = self.write(f'.local/share/Steam/steamapps/compatdata/{GAME}/pfx/save', 'keep')
        self.check_withheld(self.add('Moon Lander'), save)

    def test_exclusive_relocated_prefix(self):
        save = self.write(f'.local/share/Steam/steamapps/compatdata/{GAME}/pfx/save', 'shared')
        other = self.home / 'OtherLibrary/compatdata/3200000999'
        other.mkdir(parents=True)
        self.rows.append(self.shortcut(3200000999, 'Editor', self.write('Games/Editor/editor', 'editor')))
        (other / 'pfx').symlink_to(save.parent)
        alias = save.parents[2] / '3200000999'
        item_id = self.add('Moon Lander')
        plan = self.act('delete-preview', id=item_id)
        self.before_delete = lambda: alias.symlink_to(other)
        with self.assertRaises(server.Failure):
            self.act('delete', id=item_id, token=plan['token'], delete_data=True)
        self.before_delete = None
        self.check_withheld(item_id, alias / 'pfx/save')

    def test_exclusive_nested_executable(self):
        def add_reader():
            bookmarks = self.write('Games/Moon Lander/Reader/bookmarks', 'personal')
            shutil.copy('/usr/bin/cat', bookmarks.parent / 'reader')

        self.check_new_dependency(add_reader, 'another app')
        self.assertTrue((self.game / 'Reader/bookmarks').exists())

    def test_exclusive_shell_command(self):
        viewer = self.shortcut(3200000999, 'Viewer', '/bin/sh', '''-c 'cat "Moon Lander/data/levels.bin"' ''',
                               start_dir=self.game.parent)
        self.check_new_dependency(lambda: self.rows.append(viewer), 'launcher arguments')

    def test_exclusive_bare_command_working_directory(self):
        alias = self.home / 'Levels'
        self.rows.append(self.shortcut(3200000999, 'Viewer', 'ls', start_dir=alias))
        self.check_new_dependency(lambda: alias.symlink_to(self.game / 'data'), 'Viewer in Steam also uses')

    def test_exclusive_working_directory_link_inside_app(self):
        alias = self.game / 'levels'
        alias.symlink_to(self.home / 'Games/Keep Me')
        viewer = self.shortcut(3200000999, 'Viewer', 'ls', start_dir=alias)
        self.check_new_dependency(lambda: self.rows.append(viewer), 'Viewer in Steam also uses')

    def check_extra_launcher(self, root):
        entry = self.home / root / 'local-tool.desktop'
        body = f'[Desktop Entry]\nType=Application\nName=Reader\nExec={self.home}/Apps/LocalTool/tool document\n'
        self.check_new_dependency(lambda: self.write(entry, body), 'Reader also uses', 'Local Native Tool')

    def test_exclusive_desktop_launcher(self):
        self.check_extra_launcher('Desktop')

    def test_exclusive_login_launcher(self):
        self.check_extra_launcher('.config/autostart')

    def test_exclusive_devkit_target(self):
        editor = self.game / 'moon.sh'
        folder = self.home / 'devkit-game/Editor'
        folder.mkdir()
        self.write('devkit-game/Editor-framecontrol.json', '{"name":"Editor","target":"editor"}')
        self.write('devkit-game/Editor-settings.json', '{"compat_tool":"native"}')
        self.write('devkit-game/Editor-argv.json', '["editor"]')
        self.check_new_dependency(lambda: (folder / 'editor').symlink_to(editor), 'Editor')
        self.assertTrue(editor.exists())

    def test_exclusive_uninspectable_writer(self):
        item_id = self.add('Moon Lander')
        plan = self.act('delete-preview', id=item_id)
        program = '''import ctypes, os, sys
with open(os.environ['LEVEL'], 'ab') as stream:
    assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0
    print('ready', flush=True)
    sys.stdin.read()
'''
        level = self.game / 'data/levels.bin'
        with subprocess.Popen([sys.executable, '-c', program], cwd=self.home, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True, env={**os.environ, 'LEVEL': str(level)}) as child:
            self.assertEqual(child.stdout.readline().strip(), 'ready')
            try:
                os.listdir(f'/proc/{child.pid}/fd')
            except PermissionError:
                pass
            else:
                self.skipTest('privileged process can inspect the writer')
            self.before_delete = lambda: self.track_process(child.pid)
            with self.assertRaisesRegex(server.Failure, 'running programs'):
                self.act('delete', id=item_id, token=plan['token'])
            self.check_blocked(item_id, 'running programs')
            self.assertTrue(level.exists())

    def test_linked_executable_and_start_in_are_not_ownership(self):
        program = self.game / 'moon.sh'
        program.unlink()
        program.symlink_to(self.write('Documents/Projects/launch.sh', 'launch'))
        self.write('Documents/Projects/notes.txt', 'keep')
        self.assert_refused('Moon Lander', 'link')
        alias = self.home / 'Games/Alias'
        alias.symlink_to(self.game)
        self.rows.append(self.shortcut(3200000511, 'Alias', self.write('Games/Moon Lander/play', 'play'), start_dir=alias))
        self.assert_refused('Alias', 'link')

    def test_linked_desktop_program_parent_is_not_owned(self):
        folder = self.home / 'Apps/LocalTool'
        folder.rename(self.home / 'Apps/Other')
        folder.symlink_to(self.home / 'Apps/Other')
        self.assert_refused('Local Native Tool', 'link')

    def test_start_in_does_not_claim_a_collection(self):
        program = self.write('Downloads/Windows Games/Moon/Game.exe', 'moon')
        self.write('Downloads/Windows Games/Other/Game.exe', 'other')
        self.rows[0] = self.shortcut(GAME, 'Moon', program, start_dir=program.parents[1])
        self.assert_refused('Moon', 'folder')

    def test_recursive_changes_and_replacements_invalidate_confirmation(self):
        save = self.write(f'.local/share/Steam/steamapps/compatdata/{GAME}/pfx/save', 'mine')
        item_id = self.add('Moon Lander')
        for change in (lambda: self.write('Games/Moon Lander/data/mod', 'new'),
                       lambda: self.write('Games/replacement', 'different').replace(self.game / 'moon.sh'),
                       lambda: save.write_text('changed')):
            plan = self.act('delete-preview', id=item_id)
            change()
            with self.assertRaisesRegex(server.Failure, 'changed'):
                self.act('delete', id=item_id, token=plan['token'], delete_data=True)
            self.assertTrue(save.exists())
            self.assertTrue((self.game / 'moon.sh').exists())

    def test_final_inventory_includes_late_files_and_saves(self):
        save = self.write(f'.local/share/Steam/steamapps/compatdata/{GAME}/pfx/save', 'mine')
        item_id = self.add('Moon Lander')
        for change in (lambda: self.write('Games/Moon Lander/notes', 'keep'), lambda: save.write_text('updated')):
            plan = self.act('delete-preview', id=item_id)
            self.before_delete = change
            with self.assertRaisesRegex(server.Failure, 'changed'):
                self.act('delete', id=item_id, token=plan['token'], delete_data=True)
            self.assertTrue(save.exists())
            self.assertTrue((self.game / 'notes').exists())

    def test_dependent_desktop_entries_protect_program_and_flatpak(self):
        entry = '[Desktop Entry]\nType=Application\nName=Reader\nExec={} document\n'
        self.write('.local/share/applications/reader.desktop', entry.format(self.home / 'Apps/LocalTool/tool'))
        self.assert_refused('Local Native Tool', 'Reader also uses')
        self.write('.local/share/applications/firefox-dup.desktop', entry.format('flatpak run org.mozilla.firefox'))
        self.assert_refused('Firefox', 'Reader also uses')

    def test_incomplete_account_inventory_blocks_deletion(self):
        config = self.home / '.local/share/Steam/userdata/222222/config'
        config.mkdir(parents=True)
        rows = [self.rows[0]] + [self.shortcut(3200010000 + index, str(index), '/bin/tool') for index in range(2000)]
        (config / 'shortcuts.vdf').write_bytes(build_shortcuts_vdf(rows))
        self.assert_refused('Moon Lander', 'shortcuts.vdf')

    def test_explicit_compat_path_and_other_lepton_instances_protect_saves(self):
        save = self.write(f'.local/share/Steam/steamapps/compatdata/{GAME}/pfx/save', 'shared')
        item_id = self.add('Moon Lander')
        self.rows[2]['launch_options'] = f'STEAM_COMPAT_DATA_PATH="{save.parents[1]}" %command%'
        self.assertEqual(self.act('delete-preview', id=item_id)['data'], [])
        self.rows[2]['launch_options'] = ''
        (self.hs['ext_and_dir'] / 'instance.id').write_text(str(GAME))
        plan = self.act('delete-preview', id=item_id)
        self.assertEqual(plan['data'], [])
        self.act('delete', id=item_id, token=plan['token'], delete_data=True)
        self.assertEqual(save.read_text(), 'shared')

    def test_browser_app_selector_does_not_own_browser(self):
        browser = self.write('Apps/Chrome/chrome', 'browser')
        self.rows.append(self.shortcut(3200000503, 'Calendar', browser, '--profile-directory=Default --app-id=abcd'))
        self.assert_refused('Calendar', 'opens something')

    def test_unlinked_android_checks_live_instance_even_at_dispatch(self):
        self.write('Applications/Android/org.unlinked.reader/instance.id', '2800001009')
        save = self.write('.local/share/Steam/steamapps/compatdata/2800001009/save', 'live')
        scan = self.act('scan')
        item_id = next(row['id'] for row in scan['candidates'] if row.get('package') == 'org.unlinked.reader')
        self.act('import', scan_token=scan['scan_token'], ids=[item_id])
        plan = self.act('delete-preview', id=item_id)
        podman = self.hs['bin'] / 'podman'
        self.before_delete = lambda: podman.write_text('#!/bin/sh\necho lepton-steamlaunch-2800001009\n')
        with self.assertRaises(server.Failure):
            self.act('delete', id=item_id, token=plan['token'], delete_data=True)
        self.assertIn('running', self.act('delete-preview', id=item_id)['reason'])
        self.assertTrue(save.exists())

    def test_open_descriptor_outside_working_directory_blocks_delete(self):
        with (self.game / 'data/levels.bin').open('ab') as writer:
            child = subprocess.Popen(['sleep', '60'], cwd=self.home, pass_fds=[writer.fileno()])
        self.track_process(child.pid)
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assert_refused('Moon Lander', 'in use')

    def test_lost_reply_does_not_claim_failure_or_remove_shortcut(self):
        item_id = self.add('Moon Lander')
        plan = self.act('delete-preview', id=item_id)
        self.lose_reply = True
        with self.assertRaisesRegex(server.Failure, 'may already be gone.*Refresh'):
            self.act('delete', id=item_id, token=plan['token'])
        self.assertFalse(self.game.exists())
        self.assertEqual(self.shortcuts_removed, [])
        self.assertIn('Moon Lander', self.saved())

    def test_a_desktop_entry_goes_with_its_program(self):
        item_id = self.add("Local Native Tool")
        plan = self.act("delete-preview", id=item_id)
        self.assertEqual([f["path"] for f in plan["files"]],
                         ["~/Apps/LocalTool", "~/.local/share/applications/local-tool.desktop"])
        self.act("delete", id=item_id, token=plan["token"])
        self.assertFalse((self.home / "Apps/LocalTool").exists())
        self.assertFalse((self.home / ".local/share/applications/local-tool.desktop").exists())

    # ---- Refusals: it must be clear that the files belong to this app alone ----

    def test_refuses_a_folder_that_holds_other_things(self):
        for n, rel in enumerate(("Games/loose.sh", "Downloads/loose.sh", ".local/bin/loose.sh", "loose.sh")):
            with self.subTest(rel):
                self.rows.append(self.shortcut(3200000400 + n, f"Loose {n}", self.write(rel, "#!/bin/sh\n")))
                self.assert_refused(f"Loose {n}", "can hold other things")

    def test_refuses_a_folder_another_app_uses(self):
        second = self.write("Games/Moon Lander/editor/edit.sh", "#!/bin/sh\n")
        self.rows.append(self.shortcut(3200000500, "Moon Editor", second))
        self.assert_refused("Moon Lander", "Moon Editor in Steam also uses")

    def test_refuses_a_folder_another_shortcut_opens_a_file_from(self):
        self.rows.append(self.shortcut(3200000501, "Level Viewer", self.write("Games/Viewer/view.sh", "#!/bin/sh\n"),
                                       options=f'"{self.game}/data/levels.bin"'))
        self.assert_refused("Moon Lander", "Level Viewer in Steam also uses")

    def test_refuses_a_folder_another_account_uses(self):
        config = self.home / ".local/share/Steam/userdata/222222/config"
        config.mkdir(parents=True)
        (config / "shortcuts.vdf").write_bytes(build_shortcuts_vdf([
            self.shortcut(3200000502, "Moon for two", self.game / "moon.sh")]))
        self.assert_refused("Moon Lander", "Moon for two in Steam also uses")

    def test_refuses_a_shortcut_that_opens_something_through_another_program(self):
        launcher = self.write("Apps/Retro/retro", "#!/bin/sh\n")
        for n, options in enumerate((f"{self.home}/roms/mario.sfc", "heroic://launch/game", "-L core --rom=/roms/a",
                                     "MANGOHUD=1 %command% mario")):
            with self.subTest(options):
                self.rows = [self.shortcut(3200000600 + n, f"Mario {n}", launcher, options=options)]
                self.assert_refused(f"Mario {n}", "opens something through retro")
        self.rows = [self.shortcut(3200000610, "Retro", launcher, options="MANGOHUD=1 %command% -windowed -w 1920")]
        self.assertTrue(self.act("delete-preview", id=self.add("Retro"))["can_delete"])

    def test_refuses_a_desktop_entry_that_opens_something_through_another_program(self):
        entry = "[Desktop Entry]\nType=Application\nName={}\nExec={}\n"
        tool = self.home / "Apps/LocalTool/tool"
        self.write(".local/share/applications/mario.desktop", entry.format("Mario", f"{tool} {self.home}/roms/mario.sfc"))
        self.assert_refused("Mario", "opens something through another program")
        (self.home / '.local/share/applications/mario.desktop').unlink()
        self.write(".local/share/applications/local-tool.desktop", entry.format("Local Native Tool", f"{tool} %U"))
        self.assertTrue(self.act("delete-preview", id=self.add("Local Native Tool"))["can_delete"])

    def test_refuses_a_website_or_second_shortcut_of_a_flatpak(self):
        firefox = self.rows[3]
        self.rows = [{**firefox, "name": "Films", "launch_options": "run org.mozilla.firefox https://films.example"}]
        self.assert_refused("Firefox", "opens something through org.mozilla.firefox")
        self.rows = [firefox, {**firefox, "appid": 3200000700, "name": "Films"}]
        with self.assertRaisesRegex(frame_existing.ConflictError, "Films in Steam also uses this app"):
            frame = frame_existing_delete._Frame(frame_existing.probe_frame())
            frame_existing_delete._find({
                "name": "Firefox", "kind": "flatpak", "flatpak_id": "org.mozilla.firefox", "status": "ready",
                "shortcut_identity": frame_existing._shortcut_identity(frame.active[0]),
                "launcher": {"method": "steam_shortcut", "appid": 3200000104}}, frame)

    def test_refuses_while_the_app_is_in_use(self):
        program = subprocess.Popen(["sleep", "60"], cwd=self.game)
        self.track_process(program.pid)
        self.addCleanup(program.wait)
        self.addCleanup(program.kill)
        self.assert_refused("Moon Lander", r"in use on the Frame \(sleep\)")

    def test_refuses_while_steam_runs_it_or_is_closed(self):
        self.steam["running_appids"] = [GAME]
        self.assert_refused("Moon Lander", "is running")
        self.steam.update(running=False, active_account=None, running_appids=[])
        self.rows[0]["launch_options"] = ""
        plan = self.act("delete-preview", id=self.act("refresh")["items"][0]["id"])
        self.assertRegex(plan["reason"], "Start Steam")

    def test_refuses_apps_inside_a_shared_lepton_environment(self):
        item_id = next(c["id"] for c in self.act("scan")["candidates"] if c.get("package") == "org.adb.sideloaded")
        self.act("import", scan_token=self.act("scan")["scan_token"], ids=[item_id])
        self.assertRegex(self.act("delete-preview", id=item_id)["reason"], "shared Lepton environment")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root may change anything")
    def test_refuses_files_it_may_not_change(self):
        locked = self.game / "data"
        locked.chmod(0o555)
        self.addCleanup(locked.chmod, 0o755)
        self.assert_refused("Moon Lander", "isn't allowed to change everything")

    # ---- What was shown is what goes ----

    def test_a_change_after_the_preview_stops_the_deletion(self):
        item_id = self.add("Moon Lander")
        plan = self.act("delete-preview", id=item_id)
        self.write("Games/Moon Lander/my-mods.zip", "added later")
        with self.assertRaisesRegex(server.Failure, "changed on the Frame since you looked"):
            self.act("delete", id=item_id, token=plan["token"])
        self.assertTrue((self.game / "moon.sh").exists())

    def test_a_folder_swapped_at_the_last_moment_is_left_alone(self):
        item_id = self.add("Moon Lander")
        plan = self.act("delete-preview", id=item_id)
        precious = self.write("Documents/precious.txt", "keep")

        def swap():
            self.game.rename(self.home / "Games/moved")
            self.game.symlink_to(precious.parent)
        self.before_delete = swap
        with self.assertRaisesRegex(server.Failure, "have changed"):
            self.act("delete", id=item_id, token=plan["token"])
        self.assertTrue(precious.exists())
        self.assertTrue((self.home / "Games/moved/moon.sh").exists())
        self.assertEqual(self.shortcuts_removed, [])

    def test_another_headset_at_the_last_moment_is_left_alone(self):
        item_id = self.add("Moon Lander")
        plan = self.act("delete-preview", id=item_id)
        self.before_delete = lambda: (self.hs["etc"] / "machine-id").write_text("another\n", encoding="utf-8")
        with self.assertRaisesRegex(server.Failure, "Another Frame"):
            self.act("delete", id=item_id, token=plan["token"])
        self.assertTrue((self.game / "moon.sh").exists())

    def test_links_inside_the_folder_are_not_followed(self):
        precious = self.write("Documents/precious.txt", "keep")
        (self.game / "link").symlink_to(precious.parent)
        item_id = self.add("Moon Lander")
        plan = self.act("delete-preview", id=item_id)
        self.act("delete", id=item_id, token=plan["token"])
        self.assertFalse(self.game.exists())
        self.assertTrue(precious.exists())

    def test_a_shortcut_steam_keeps_is_reported(self):
        item_id = self.add("Moon Lander")
        plan = self.act("delete-preview", id=item_id)
        self.shortcut_error = "Steam went away"
        with self.assertRaisesRegex(server.Failure, 'original Steam account.*Remove reference'):
            self.act('delete', id=item_id, token=plan['token'])
        self.assertFalse(self.game.exists())
        self.assertEqual(self.saved(), ['Moon Lander'])

    def test_pending_artwork_protects_files_shortcut_and_reference(self):
        item_id = self.add('Moon Lander')
        plan = self.act('delete-preview', id=item_id)
        path = f'.local/share/frame-control/imported-artwork/{item_id}/grid.original'
        self.before_delete = lambda: self.write(path, 'old cover')
        with self.assertRaisesRegex(server.Failure, 'Reset custom artwork'):
            self.act('delete', id=item_id, token=plan['token'])
        self.assertIn('artwork', self.act('delete-preview', id=item_id)['reason'])
        self.assertEqual((self.home / path).read_text(), 'old cover')
        self.assertTrue(self.game.exists())
        self.assertEqual(self.shortcuts_removed, [])
        self.assertEqual(self.saved(), ['Moon Lander'])

    def test_another_account_at_dispatch_cancels_before_file_removal(self):
        item_id = self.add('Moon Lander')
        plan = self.act('delete-preview', id=item_id)
        self.before_delete = lambda: self.steam.update(active_account='222222')
        with self.assertRaisesRegex(server.Failure, 'changed'):
            self.act('delete', id=item_id, token=plan['token'])
        self.assertTrue(self.game.exists())
        self.assertEqual(self.shortcuts_removed, [])

    def test_waits_for_an_install(self):
        item_id = self.add("Moon Lander")
        plan = self.act("delete-preview", id=item_id)
        with mock.patch.object(frame_android, "_install_lock") as lock:
            lock.acquire.return_value = False
            with self.assertRaisesRegex(server.Failure, "An install is running"):
                self.act("delete", id=item_id, token=plan["token"])
        self.assertTrue((self.game / "moon.sh").exists())

    def test_bad_requests_never_reach_the_frame(self):
        good = {"id": "imp_" + "0" * 16, "token": "0" * 64}
        for bad in ({"id": "../x"}, {"token": None}, {"token": "short"}, {"delete_data": "yes"}):
            with self.subTest(bad), self.assertRaises(server.Failure) as ctx:
                self.act("delete", **{**good, **bad})
            self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(self.commands, [])


if __name__ == "__main__":
    unittest.main()
