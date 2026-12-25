"""Deleting an imported app from the Frame (ui/frame_existing_delete.py).

The real scripts run against a synthetic Frame in a temporary folder.
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ui"))

import frame_android  # noqa: E402
import frame_existing  # noqa: E402
import frame_existing_delete  # noqa: E402
import frame_titles  # noqa: E402
import server  # noqa: E402
from test_frame_existing import build_shortcuts_vdf, make_synthetic_headset, snapshot_tree  # noqa: E402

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
        self.steam = {"running": True, "active_account": ACCOUNT, "running_appids": []}
        self.commands = []
        self.shortcuts_removed = []
        self.shortcut_error = None
        self.before_delete = None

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

    def write(self, rel, text):
        path = self.home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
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
            input = input.replace("cef = _cef_probe()", f"cef = {({**self.steam, 'shortcuts': self.rows})!r}")
        env = {**os.environ, "HOME": str(self.home), "PATH": f"{self.hs['bin']}{os.pathsep}{os.environ['PATH']}"}
        r = subprocess.run(cmd, shell=isinstance(cmd, str), input=input, env=env, cwd="/", capture_output=True,
                           text=True, timeout=60)
        if r.returncode:
            raise frame_android.FrameError(r.stderr)
        return r.stdout

    def shortcut_tool(self, *args, **_kwargs):
        if self.shortcut_error:
            raise frame_android.FrameError(self.shortcut_error)
        self.shortcuts_removed.append(args)
        return "{}"

    def act(self, action, **body):
        return server.imported_action({"action": action, **body})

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
        self.assertEqual(self.shortcuts_removed, [("remove", str(GAME))])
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
        saves = self.write(".var/app/org.mozilla.firefox/profile", "bookmarks")
        item_id = self.add("Firefox")
        plan = self.act("delete-preview", id=item_id)
        self.assertEqual((plan["flatpak"], plan["files"], plan["shortcut"]), ("org.mozilla.firefox", [], "Firefox"))
        self.assertEqual([d["path"] for d in plan["data"]], ["~/.var/app/org.mozilla.firefox"])
        self.act("delete", id=item_id, token=plan["token"])
        self.assertIn("flatpak uninstall --user -y --noninteractive -- org.mozilla.firefox",
                      self.hs["log"].read_text(encoding="utf-8"))
        self.assertTrue(saves.exists())

    def test_devkit_games_go_through_steams_own_tool(self):
        item_id = self.add("Valve Client Build")
        plan = self.act("delete-preview", id=item_id)
        self.assertEqual([f["path"] for f in plan["files"]], ["~/devkit-game/ValveClientBuild"])
        self.assertTrue(plan["data_always"])
        with mock.patch.object(frame_titles, "remove") as remove:
            self.act("delete", id=item_id, token=plan["token"])
        remove.assert_called_once_with("ValveClientBuild")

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
        self.rows = [self.shortcut(3200000610, "Fine", launcher, options="MANGOHUD=1 %command% -windowed -w 1920")]
        self.assertTrue(self.act("delete-preview", id=self.add("Fine"))["can_delete"])

    def test_refuses_a_desktop_entry_that_opens_something_through_another_program(self):
        entry = "[Desktop Entry]\nType=Application\nName={}\nExec={}\n"
        tool = self.home / "Apps/LocalTool/tool"
        self.write(".local/share/applications/mario.desktop", entry.format("Mario", f"{tool} {self.home}/roms/mario.sfc"))
        self.assert_refused("Mario", "opens something through another program")
        self.write(".local/share/applications/local-tool.desktop", entry.format("Local Native Tool", f"{tool} --new %U"))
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
                "launcher": {"method": "steam_shortcut", "appid": 3200000104}}, frame)

    def test_refuses_while_the_app_is_in_use(self):
        program = subprocess.Popen(["sleep", "60"], cwd=self.game)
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
        res = self.act("delete", id=item_id, token=plan["token"])
        self.assertIn("Remove it in Steam", res["message"])
        self.assertEqual(self.saved(), [])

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
