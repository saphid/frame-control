"""Run the imported artwork API and Frame-side script on a synthetic Frame."""
import sandbox  # noqa: F401
import base64
import contextlib
import errno
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ui"))
import frame_android
import frame_existing
import server
from test_frame_existing import (make_synthetic_headset, run_probe_against_headset, snapshot_tree,
                                 build_shortcuts_vdf, _vdf_str)

PNG = (ROOT / "tests/fixtures/library/icon.png").read_bytes()
JPG = (ROOT / "tests/fixtures/library/icon.jpg").read_bytes()
OTHER_PNG = (ROOT / "site/public/apple-touch-icon.png").read_bytes()
APP = 3200000101


@unittest.skipIf(os.name == "nt", "Synthetic POSIX Frame")
class ImportedArtwork(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.hs = make_synthetic_headset(root / "synthetic")
        self.grid = self.hs["acct1_vdf"].parent / "grid"
        self.grid.mkdir()
        self.cover = self.grid / f"{APP}p.png"
        self.cover.write_bytes(PNG)
        self.icon = str(self.hs["ext_and_dir"] / "original.png")
        Path(self.icon).write_bytes(PNG)
        self.old_icon = self.icon
        self.before = snapshot_tree(self.hs["ext_and_dir"])
        self.probe = run_probe_against_headset(self.hs, active_account="111111", steam_running=True)
        self.hid = self.probe["headset_id"]
        for mock in (
            patch.dict(os.environ, {"HOME": str(self.hs["home"]), "FRAME_CONTROL_DATA_DIR": str(root / "data")}),
            patch.object(frame_android, "ssh", side_effect=self.ssh),
            patch.object(frame_existing, "probe_frame", return_value=self.probe),
            patch.object(server, "ensure_master"),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.addCleanup(frame_existing.clear_scans)
        report = frame_existing.scan()
        self.id = next(c["id"] for c in report["candidates"] if c["name"] == "Quest Media Player")
        result = frame_existing.import_selected(report["scan_token"], [self.id])
        self.select_reference(result["imported"][0])
        self.art = self.hs["home"] / ".local/share/frame-control/imported-artwork" / self.id

    def select_reference(self, item):
        self.ref = item['import_ref']
        self.query = f"kind=imported&id={self.id}&headset={self.hid}&import_ref={self.ref}"

    def ssh(self, cmd, input, timeout):
        self.assertEqual(cmd, "python3 -")
        script = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
        script = script.replace("print(json.dumps(imported_artwork(", "setup_steam(steam)\nprint(json.dumps(imported_artwork(")
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output), patch.dict(sys.modules):
                exec(script, {"setup_steam": self.setup_steam})
        except SystemExit as error:
            raise frame_android.FrameError(str(error)) from None
        return output.getvalue()

    def setup_steam(self, steam):
        def dispatch(js, timeout=None, before_call=None):
            if before_call:
                before_call()
            return self.evaluate(js, timeout)
        steam.evaluate = dispatch

    def evaluate(self, js, timeout=None):
        # Stand in for Chromium's canvas and Steam's artwork APIs. Steam
        # leaves the other extension in place and stores the icon by path.
        if "renderLibraryArtwork(" in js:
            source = json.loads(js.rsplit("renderLibraryArtwork(", 1)[1][:-1])
            return {"images": source["images"]}
        self.assertIn(f"const id = {APP};", js)
        self.assertIn("String(111111)", js)
        if "return liveIcons;" in js:
            return [[APP, self.icon]]
        if "return typeof d.strShortcutIcon" in js:
            return self.icon
        if "SetShortcutIcon" in js:
            self.icon = json.JSONDecoder().raw_decode(js.split("SetShortcutIcon(id, ")[1])[0]
            return
        suffix = ("p", "_hero", "_logo", "")
        if "SetCustomArtworkForApp" in js:
            raw, ext, kind = json.loads("[" + js.split("SetCustomArtworkForApp(id, ")[1].split(");")[0] + "]")
            (self.grid / f"{APP}{suffix[kind]}.{ext}").write_bytes(base64.b64decode(raw))
        elif "ClearCustomArtworkForApp" in js:
            kind = int(re.search(r"ClearCustomArtworkForApp\(id, (\d)\)", js)[1])
            for path in self.grid.glob(f"{APP}{suffix[kind]}.*"):
                path.unlink()

    def upload(self, slot, raw=PNG):
        return server.custom_artwork_upload("imported", self.id, slot, raw, self.hid, self.ref)

    def reset(self, slot="all"):
        return server.custom_artwork_post({"kind": "imported", "id": self.id, "headset": self.hid,
                                           "import_ref": self.ref, "action": "reset", "slot": slot})

    def keep_request(self, slot, status=None):
        status = status or server.custom_artwork_status(self.query)
        info = next(s for s in status['slots'] if s['slot'] == slot)
        self.assertTrue(info['can_keep'])
        return dict(kind='imported', id=self.id, headset=self.hid, import_ref=self.ref,
                    action='keep', slot=slot, keep_revision=info.get('keep_revision'))

    def stop_before_setter(self, slot, image):
        evaluate = self.evaluate

        def stop(js, timeout=None):
            if 'SetShortcutIcon' in js or 'SetCustomArtworkForApp' in js:
                raise KeyboardInterrupt
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.upload(slot, image)
        self.refresh_probe()
        return self.keep_request(slot)

    def test_timeout_with_open_writer_cannot_restore_over_live_prefix(self):
        self.check_open_writer(timeout_reply=True)

    def test_returned_setter_with_open_writer_cannot_damage_restored_original(self):
        self.check_open_writer(timeout_reply=False)

    def check_open_writer(self, timeout_reply):
        self.cover.unlink()
        jpeg = self.cover.with_suffix('.jpg')
        personal = JPG[:2] + b'\xff\xfe\x00\x07Steam' + JPG[2:]
        jpeg.write_bytes(personal)
        evaluate, writers = self.evaluate, []

        def partial(js, timeout=None):
            if 'SetCustomArtworkForApp' in js:
                writers.append(jpeg.open('wb', buffering=0))
                writers[0].write(JPG[:100])
                if timeout_reply:
                    raise TimeoutError()
                return
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=partial), self.assertRaises(server.Failure):
            self.upload('grid', JPG)
        with writers[0] as writer:
            self.refresh_probe()
            self.keep_request('grid')
            if not timeout_reply:
                self.remove(headset=self.hid)
                writer.write(JPG[100:])
                self.assertEqual(jpeg.read_bytes(), personal)
                return
            saved = snapshot_tree(self.art)
            with self.assertRaises(server.Failure):
                self.remove(headset=self.hid)
            with self.assertRaises(server.Failure):
                self.reset('grid')
            self.assertEqual(snapshot_tree(self.art), saved)
            self.assertEqual(jpeg.read_bytes(), JPG[:100])
            writer.write(JPG[100:])
        self.remove(headset=self.hid)
        self.assertEqual(jpeg.read_bytes(), personal)

    def retarget_link(self, refresh=True, bare=False):
        self.remove(headset=self.hid)
        link = self.hs['bin'] / 'selected-game' if bare else self.hs['home'] / 'Apps/active'
        link.symlink_to(self.hs['heroic'])
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([{
            'appid': APP, 'name': 'Active', 'exe': link.name if bare else f'"{link}"', 'start_dir': f'"{link.parent}"',
        }]))
        self.refresh_probe()
        report = frame_existing.scan()
        self.id = next(c['id'] for c in report['candidates'] if c['name'] == 'Active')
        self.select_reference(frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0])
        self.art = self.art.parent / self.id
        self.upload('grid', JPG)
        self.upload('icon', OTHER_PNG)
        replacement = link.with_name('another-game')
        replacement.write_bytes(self.hs['heroic'].read_bytes())
        replacement.chmod(0o755)
        link.unlink()
        link.symlink_to(replacement)
        if refresh:
            self.refresh_probe()
        return snapshot_tree(self.art)

    def test_path_launcher_retargeted_after_probe(self):
        with patch.dict(os.environ, PATH=str(self.hs['bin']) + os.pathsep + os.environ['PATH']):
            saved = self.retarget_link(refresh=False, bare=True)
            with self.assertRaisesRegex(server.Failure, 'shortcut changed'):
                self.remove(headset=self.hid)
        self.assertEqual(snapshot_tree(self.art), saved)
        self.assertFalse(self.cover.exists())

    def test_package_replaced_while_rendering(self):
        from test_frame_existing import make_test_apk
        self.upload('grid', JPG)
        self.refresh_probe()
        saved = snapshot_tree(self.art)
        evaluate = self.evaluate

        def replace(js, timeout=None):
            if 'renderLibraryArtwork(' in js:
                (self.hs['ext_and_dir'] / 'player.apk').write_bytes(make_test_apk('org.external.different'))
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=replace), self.assertRaisesRegex(server.Failure, 'changed'):
            self.upload('logo')
        self.assertFalse((self.grid / f'{APP}_logo.png').exists())
        self.assertEqual(snapshot_tree(self.art), saved)

    def test_first_upload_rejects_repurposed_launcher(self):
        self.remove(headset=self.hid)
        exe = self.hs['heroic']
        row = {'appid': APP, 'name': 'First game', 'exe': f'"{exe}"', 'start_dir': f'"{exe.parent}"',
               'launch_options': 'heroic://launch/legendary/FirstGame'}
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([row]))
        self.refresh_probe()
        report = frame_existing.scan()
        self.id = next(c['id'] for c in report['candidates'] if c['name'] == row['name'])
        self.select_reference(frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0])
        self.assertEqual(server.custom_artwork_status(self.query)['custom_slots'], [])
        row.update(name='Second game', launch_options='heroic://launch/legendary/SecondGame')
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([row]))
        self.refresh_probe()
        frame_android.ssh.reset_mock()
        with self.assertRaisesRegex(server.Failure, 'shortcut changed'):
            self.upload('grid', JPG)
        frame_android.ssh.assert_not_called()
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.assertFalse(self.cover.with_suffix('.jpg').exists())
        server.imported_action(dict(action='remove', id=self.id, headset=self.hid, import_ref=self.ref))
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))

    def test_legacy_picker_binds_first_verified_view(self):
        store = frame_existing._load_store()
        item = next(iter(store['targets'].values()))['items'][0]
        del item['artwork_signature']
        del item['import_ref']
        frame_existing._save_store(store)
        self.select_reference(frame_existing.saved_items_for(headset_id=self.hid)[0])
        with self.assertRaisesRegex(server.Failure, 'Open artwork'):
            self.upload('grid', JPG)
        self.assertEqual(server.custom_artwork_status(self.query)['custom_slots'], [])
        self.assertFalse(self.art.exists())
        row = next(s for s in self.probe['vdf_shortcuts']['111111'] if s['appid'] == APP)
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([{**row, 'launch_options': '--changed'}]))
        self.refresh_probe()
        with self.assertRaisesRegex(server.Failure, 'shortcut changed'):
            self.upload('grid', JPG)
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([row]))
        self.refresh_probe()
        self.upload('grid', JPG)
        self.reset('grid')
        self.assertEqual(self.cover.read_bytes(), PNG)

    def test_wrapper_import_binds_package_before_launcher_exposes_replacement(self):
        from test_frame_existing import make_test_apk
        self.remove(headset=self.hid)
        folder = self.hs['ext_and_dir']
        launcher = folder / 'run-lepton.sh'
        launcher.rename(folder / 'start.sh')
        launcher.write_text('#!/bin/sh\nexec ./start.sh\n')
        launcher.chmod(0o755)
        self.refresh_probe()
        report = frame_existing.scan()
        item = frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0]
        self.select_reference(item)
        self.assertEqual(server.custom_artwork_status(self.query)['custom_slots'], [])
        (folder / 'player.apk').write_bytes(make_test_apk('org.external.different'))
        (folder / 'start.sh').replace(launcher)
        self.refresh_probe()
        with self.assertRaisesRegex(server.Failure, 'changed'):
            self.upload('grid', JPG)
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.assertFalse(self.cover.with_suffix('.jpg').exists())
        self.assertTrue(item.get('package'))

    def test_options_only_android_shortcut_detects_new_package_and_can_forget(self):
        self.check_options_only_shortcut(split=False)

    def test_split_launcher_options_detect_new_package_and_allow_forget(self):
        self.check_options_only_shortcut(split=True)

    def check_options_only_shortcut(self, split):
        from test_frame_existing import make_test_apk
        self.remove(headset=self.hid)
        folder = self.hs['ext_and_dir']
        apk = folder / 'player.apk'
        apk.unlink()
        launcher = (self.hs['bin'] if split else folder) / 'start.sh'
        launcher.write_text('#!/bin/sh\nexec "$@"\n')
        launcher.chmod(0o755)
        row = dict(appid=APP, name='Player', exe=f'"{launcher}"', start_dir=f'"{folder}"', launch_options='./run-lepton.sh')
        plain = dict(row, appid=3200000103, name='Plain', launch_options='')
        cef = [dict(row, start_dir='')] if split else []
        saved_row = dict(row, launch_options='') if split else row
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([plain, saved_row]))
        self.refresh_probe(cef)
        report = frame_existing.scan()
        self.id = next(c['id'] for c in report['candidates'] if c['name'] == 'Player')
        item = frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0]
        self.assertFalse(item.get('package'))
        self.select_reference(item)
        self.upload('grid', JPG)
        saved = snapshot_tree(self.art.parent / self.id)
        apk.write_bytes(make_test_apk('org.external.different'))
        self.refresh_probe(cef)
        current = frame_existing.list_imported(force_probe=True)['items'][0]
        self.assertNotEqual(current['status'], 'ready')
        self.assertFalse(current['launch_supported'])
        self.assertTrue(current['can_forget'])
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        self.remove(headset=self.hid, forget_only=True)
        self.assertEqual(snapshot_tree(self.art.parent / self.id), saved)
        self.assertEqual(self.cover.with_suffix('.jpg').read_bytes(), JPG)
        report = frame_existing.scan()
        self.assertFalse(next(c for c in report['candidates'] if c['name'] == 'Plain').get('package'))
        item = frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0]
        self.assertEqual(item['package'], 'org.external.different')

    def test_unmanaged_folder_first_apk_allows_forget(self):
        self.check_folder_apk('add')

    def test_unmanaged_folder_last_apk_allows_forget(self):
        self.check_folder_apk('remove')

    def test_unmanaged_folder_split_launcher_first_apk_allows_forget(self):
        self.check_folder_apk('add', split=True)

    def test_package_named_folder_still_verifies_without_apk(self):
        self.check_folder_apk('remove', named=True)

    def test_nested_start_first_apk_allows_forget(self):
        self.check_folder_apk('add', nested='start')

    def test_nested_launcher_first_apk_allows_forget(self):
        self.check_folder_apk('add', nested='launcher')

    def test_nested_launcher_last_apk_allows_forget(self):
        self.check_folder_apk('remove', nested='launcher')

    def test_nested_shared_directory_replaced_apk_allows_forget(self):
        self.check_folder_apk('replace', nested='both')

    def test_nested_plain_launcher_conflicting_root_apk_blocks_import(self):
        self.check_folder_apk('conflict', nested='both')

    def test_nested_invalid_apk_blocks_package_name_fallback(self):
        self.check_folder_apk('invalid', nested='start', named=True)

    def check_folder_apk(self, change, *, named=False, split=False, nested=None):
        from test_frame_existing import make_test_apk
        self.remove(headset=self.hid)
        package = 'org.external.player'
        folder = self.hs['home'] / 'Applications/Android' / (package if named else 'Player')
        folder.mkdir()
        content = folder / 'content' if nested else folder
        content.mkdir(exist_ok=True)
        launcher = (content if nested in ('launcher', 'both') else folder) / 'launch.sh'
        start = content if nested in ('start', 'both') else folder
        command = 'exec "$@"' if split or change == 'conflict' else 'exec lepton waitforexitandrun -- "$PWD/player.apk"'
        launcher.write_text(f'#!/bin/sh\n{command}\n')
        launcher.chmod(0o755)
        apk = content / 'player.apk'
        if change != 'add':
            apk.write_bytes(make_test_apk(package))
        row = dict(appid=APP, name='Player', exe=f'"{launcher}"', start_dir=f'"{start}"')
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([row]))
        cef = [dict(row, start_dir='', launch_options='./run-lepton.sh')] if split else []
        self.refresh_probe(cef)
        report = frame_existing.scan()
        self.id = next(c['id'] for c in report['candidates'] if c['launcher'].get('appid') == APP)
        item = frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0]
        self.assertEqual(item['android_folder'], folder.name)
        self.assertEqual(item.get('package'), None if change == 'add' else package)
        self.select_reference(item)
        self.upload('grid', JPG)
        saved = snapshot_tree(self.art.parent / self.id)
        if change == 'conflict':
            (folder / 'second.apk').write_bytes(make_test_apk('org.external.changed'))
        elif change == 'invalid':
            apk.write_bytes(b'incomplete')
        elif change == 'remove':
            apk.unlink()
        else:
            apk.write_bytes(make_test_apk('org.external.changed'))
        if nested:
            # The client still has the old probe when the Frame receives the edit.
            with self.assertRaisesRegex(server.Failure, 'Android app'):
                self.upload('logo', OTHER_PNG)
            self.assertFalse((self.grid / f'{APP}_logo.png').exists())
        self.refresh_probe(cef)
        current = frame_existing.list_imported(force_probe=True)['items'][0]
        if named and change == 'remove':
            self.assertEqual(current['status'], 'ready')
            self.remove(headset=self.hid)
            self.assertEqual(self.cover.read_bytes(), PNG)
            return
        self.assertNotEqual(current['status'], 'ready')
        self.assertFalse(current['launch_supported'])
        self.assertTrue(current['can_forget'])
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        self.remove(headset=self.hid, forget_only=True)
        self.assertEqual(snapshot_tree(self.art.parent / self.id), saved)
        self.assertEqual(self.cover.with_suffix('.jpg').read_bytes(), JPG)
        report = frame_existing.scan()
        if change in ('conflict', 'invalid'):
            self.assertNotIn(self.id, [c['id'] for c in report['candidates']])
            reason = '2 APK' if change == 'conflict' else 'could not be verified'
            self.assertTrue(any(reason in row['reason'] for row in report['skipped']))
        else:
            item = frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0]
            self.assertEqual(item.get('package'), None if change == 'remove' else 'org.external.changed')

    def test_unknown_package_needs_review_when_apk_appears(self):
        self.upload('grid', JPG)
        store = frame_existing._load_store()
        item = next(iter(store['targets'].values()))['items'][0]
        item['package'] = None
        frame_existing._save_store(store)
        self.refresh_probe()
        current = frame_existing.list_imported(force_probe=True)['items'][0]
        self.assertNotEqual(current['status'], 'ready')
        self.assertTrue(current['can_forget'])
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        self.remove(headset=self.hid, forget_only=True)
        self.assertTrue((self.art / 'grid.original').exists())

    def test_wrapper_replacement_allows_forget_without_restoring(self):
        from test_frame_existing import make_test_apk
        self.upload('grid', JPG)
        saved = snapshot_tree(self.art)
        folder = self.hs['ext_and_dir']
        (folder / 'player.apk').write_bytes(make_test_apk('org.external.different'))
        launcher = folder / 'run-lepton.sh'
        launcher.rename(folder / 'start.sh')
        launcher.write_text('#!/bin/sh\nexec ./start.sh\n')
        launcher.chmod(0o755)
        self.refresh_probe()
        item = frame_existing.list_imported(force_probe=True)['items'][0]
        self.assertNotEqual(item['status'], 'ready')
        self.assertTrue(item['can_forget'])
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        self.remove(headset=self.hid, forget_only=True)
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))
        self.assertEqual(snapshot_tree(self.art), saved)
        self.assertEqual(self.cover.with_suffix('.jpg').read_bytes(), JPG)

    def test_archived_icon_preserves_logo_without_pinning_it(self):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        self.icon = str(logo)
        self.save_icon(self.icon)
        self.refresh_probe()
        self.upload('icon', OTHER_PNG)
        self.save_icon(self.icon)
        server.custom_artwork_post(self.stop_before_setter('icon', PNG))
        self.icon = self.old_icon
        self.save_icon(self.icon)
        self.refresh_probe()
        self.reset('logo')
        self.assertFalse(logo.exists())
        self.upload('logo', OTHER_PNG)
        self.remove(headset=self.hid)
        self.assertFalse(logo.exists())
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))
        archive, = self.art.glob('kept-*/icon.original')
        self.assertEqual(json.loads(archive.read_bytes()), str(logo))
        copy, = archive.parent.glob('*.png')
        self.assertEqual(copy.read_bytes(), PNG)
        self.assertEqual(self.icon, self.old_icon)

    @contextlib.contextmanager
    def partial_details(self, icons):
        folder = self.hs['ext_and_dir']
        details = {'strShortcutExe': f'"{folder}/run-lepton.sh"', 'strShortcutStartDir': f'"{folder}"', 'strLaunchOptions': ''}
        evaluate = self.evaluate

        def live(js, timeout=None):
            if 'SteamClient.Apps.SetShortcutIcon(' in js:
                evaluate(js, timeout)
                icons[APP] = self.icon
                return
            if 'return liveIcons;' not in js and 'return typeof d.strShortcutIcon' not in js:
                return evaluate(js, timeout)
            program = """
            const loginStore = {accountID:111111}, cached = DETAILS, icons = ICONS;
            const appStore = {allApps:Object.keys(icons).map(id=>({appid:+id,app_type:1073741824}))};
            const appDetailsStore = {GetAppDetails: () => cached};
            const SteamClient = {Apps:{RegisterForAppDetails(id,cb) {
              cb({...cached,strShortcutIcon:icons[id]}); return {unregister(){}};
            }}};
            EXPR.then(value => console.log(JSON.stringify(value)));
            """.replace('DETAILS', json.dumps(details)).replace('ICONS', json.dumps(icons)).replace('EXPR', js)
            result = subprocess.run(['node'], input=program, text=True, capture_output=True, check=True)
            return json.loads(result.stdout)

        with patch.object(self, 'evaluate', side_effect=live):
            yield

    def test_unavailable_live_icon_cannot_restore_over_new_unsaved_choice(self):
        self.save_icon(self.old_icon)
        self.refresh_probe()
        self.upload('icon', OTHER_PNG)
        managed = Path(self.icon)
        self.save_icon(self.icon)
        self.refresh_probe()
        personal = self.grid / 'personal.png'
        personal.write_bytes(PNG)
        self.icon = str(personal)
        with self.partial_details({APP: self.icon}):
            self.assertEqual(server.custom_artwork_image(self.query + '&slot=icon'), (PNG, 'image/png'))
        with self.partial_details({APP: None}), patch('time.sleep'):
            with self.assertRaisesRegex(server.Failure, 'icon'):
                self.remove(headset=self.hid)
        self.assertEqual(self.icon, str(personal))
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        self.assertEqual(json.loads((self.art / 'icon.original').read_bytes()), self.old_icon)
        self.assertEqual(managed.read_bytes(), OTHER_PNG)
        self.remove(headset=self.hid)
        self.assertEqual(self.icon, str(personal))
        self.assertEqual(personal.read_bytes(), PNG)

    def test_live_icon_changes_between_save_and_setter(self):
        self.upload('icon', OTHER_PNG)
        managed = self.icon
        self.save_icon(managed)
        self.refresh_probe()
        evaluate = self.evaluate
        folder = self.hs['ext_and_dir']
        details = dict(strShortcutExe=f'"{folder}/run-lepton.sh"', strShortcutStartDir=f'"{folder}"', strLaunchOptions='')

        def edit(js, timeout=None):
            if 'SetShortcutIcon' not in js:
                return evaluate(js, timeout)
            self.icon = ''  # The person cleared the icon while the journal was syncing.
            program = """
            const loginStore = {accountID:111111}, cached = DETAILS;
            const appStore = {allApps:[{appid:3200000101,app_type:1073741824}]};
            const appDetailsStore = {GetAppDetails: () => cached};
            const SteamClient = {Apps:{RegisterForAppDetails(id,cb) {
              cb({...cached,strShortcutIcon:''}); return {unregister(){}};
            }, SetShortcutIcon() {console.log('called')}}};
            EXPR.then(set => set()).catch(e=>console.log(e.message));
            """.replace('DETAILS', json.dumps(details)).replace('EXPR', js)
            result = subprocess.run(['node'], input=program, text=True, capture_output=True, check=True).stdout.strip()
            self.assertNotIn('called', result)
            raise SystemExit(result)

        with patch.object(self, 'evaluate', side_effect=edit), self.assertRaisesRegex(server.Failure, 'icon changed'):
            self.remove(headset=self.hid)
        self.assertEqual(self.icon, '')
        self.assertEqual(Path(managed).read_bytes(), OTHER_PNG)
        server.custom_artwork_post(self.keep_request('icon'))
        self.remove(headset=self.hid)
        self.assertEqual(self.icon, '')

    def test_partial_details_protect_unsaved_primary_icon(self):
        self.save_icon(self.old_icon)
        self.refresh_probe()
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        for icon in (str(logo), None):
            with self.subTest(icon=icon), self.partial_details({APP: icon}), self.assertRaisesRegex(server.Failure, 'icon'):
                self.remove(headset=self.hid)
            self.assertEqual(logo.read_bytes(), PNG)
            self.assertTrue((self.art / 'logo.original').exists())

    def test_partial_details_can_verify_unrelated_sibling(self):
        self.upload('logo')
        self.save_other_shortcut_icon(self.old_icon)
        with self.partial_details({APP: '', 3200000103: self.old_icon}):
            self.remove(headset=self.hid)
        self.assertFalse((self.grid / f'{APP}_logo.png').exists())
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))

    def test_uncached_shortcut_details_protect_live_icon(self):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        folder = self.hs['ext_and_dir']
        details = {'strShortcutExe': f'"{folder}/run-lepton.sh"', 'strShortcutStartDir': f'"{folder}"', 'strLaunchOptions': ''}
        evaluate = self.evaluate
        seen = []

        def live(js, timeout=None):
            if 'return liveIcons;' not in js:
                return evaluate(js, timeout)
            program = """
            const loginStore = {accountID:111111};
            const appStore = {allApps:[3200000101,3200000103].map(appid=>({appid,app_type:1073741824}))};
            const appDetailsStore = {GetAppDetails: id => id === 3200000101 ? DETAILS : undefined};
            const SteamClient = {Apps:{RegisterForAppDetails(id,cb) {
              cb({strShortcutIcon:LOGO}); return {unregister(){}};
            }}};
            EXPR.then(value => console.log(JSON.stringify(value)));
            """.replace('DETAILS', json.dumps(dict(details, strShortcutIcon=self.icon))).replace('LOGO', json.dumps(str(logo))).replace('EXPR', js)
            result = subprocess.run(['node'], input=program, text=True, capture_output=True, check=True)
            rows = json.loads(result.stdout)
            seen.extend(rows)
            return rows

        with patch.object(self, 'evaluate', side_effect=live), self.assertRaisesRegex(server.Failure, 'icon'):
            self.remove(headset=self.hid)
        self.assertIn([3200000103, str(logo)], seen)
        self.assertEqual(logo.read_bytes(), PNG)
        self.assertTrue((self.art / 'logo.original').exists())

    def test_unavailable_live_details_do_not_trust_an_old_vdf(self):
        self.upload('logo')
        evaluate = self.evaluate

        def missing(js, timeout=None):
            return [[3200000103, None]] if 'return liveIcons;' in js else evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=missing), self.assertRaisesRegex(server.Failure, 'icon'):
            self.remove(headset=self.hid)
        self.assertEqual((self.grid / f'{APP}_logo.png').read_bytes(), PNG)

    def test_linked_inactive_vdf_protects_managed_png(self):
        self.upload('icon', OTHER_PNG)
        icon = Path(self.icon)
        config = self.hs['acct1_vdf'].parents[2] / '222222/config'
        config.mkdir(parents=True, exist_ok=True)
        raw = build_shortcuts_vdf([{'appid': 3200000103, 'name': 'Other', 'exe': 'other'}])
        saved = config / 'other.vdf'
        saved.write_bytes(raw[:-3] + _vdf_str('icon', str(icon)) + raw[-3:])
        (config / 'shortcuts.vdf').symlink_to(saved)
        self.refresh_probe()
        self.remove(headset=self.hid)
        self.assertEqual(icon.read_bytes(), OTHER_PNG)
        self.assertEqual(self.icon, self.old_icon)

    def test_saved_icon_selected_during_backup_sync_blocks_reset(self):
        self.check_backup_sync(remove=False, saved=True)

    def test_saved_icon_selected_during_backup_sync_blocks_remove(self):
        self.check_backup_sync(remove=True, saved=True)

    def test_live_sibling_selected_during_backup_sync_blocks_reset(self):
        self.check_backup_sync(remove=False, saved=False)

    def test_live_sibling_selected_during_backup_sync_blocks_remove(self):
        self.check_backup_sync(remove=True, saved=False)

    def check_backup_sync(self, remove, saved):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        self.icon = str(logo)
        self.save_icon(self.icon)
        self.refresh_probe()
        self.upload('icon', OTHER_PNG)
        self.save_icon(self.icon)
        self.refresh_probe()
        logo.with_suffix('.jpg').write_bytes(JPG)
        icons = {APP: self.icon, 3200000103: '', 3200000105: ''}
        sync = os.fsync
        selected = False

        def select(fd):
            nonlocal selected
            sync(fd)
            if not selected:
                selected = True
                if saved:
                    self.save_icon(str(logo))
                else:
                    icons[3200000103] = str(logo)

        def change():
            if remove:
                self.remove(headset=self.hid)
            else:
                self.reset('logo')

        with self.partial_details(icons), patch('os.fsync', side_effect=select), self.assertRaisesRegex(server.Failure, 'icon'):
            change()
        self.assertTrue(selected)
        self.assertEqual(logo.read_bytes(), PNG)
        self.assertEqual(logo.with_suffix('.jpg').read_bytes(), JPG)
        self.assertTrue((self.art / 'logo.original').exists())
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        self.save_icon(self.icon)
        change()
        self.assertFalse(logo.exists())
        self.assertEqual(logo.with_suffix('.jpg').read_bytes(), JPG)

    def test_icon_selected_during_journal_sync_blocks_clear(self):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        self.refresh_probe()
        sync = os.fsync

        def select(fd):
            sync(fd)
            self.icon = str(logo)
            self.save_icon(self.icon)

        with patch('os.fsync', side_effect=select), self.assertRaisesRegex(server.Failure, 'icon'):
            self.remove(headset=self.hid)
        self.assertEqual(logo.read_bytes(), PNG)
        self.assertTrue((self.art / 'logo.original').exists())
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))

    def test_archived_variant_can_be_forgotten_after_another_options_change(self):
        self.upload('grid', JPG)
        row = next(s for s in self.probe['vdf_shortcuts']['111111'] if s['appid'] == APP)
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([{**row, 'launch_options': '--second'}]))
        self.refresh_probe()
        self.remove(headset=self.hid, forget_only=True)
        self.refresh_probe()
        report = frame_existing.scan()
        item = frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0]
        self.select_reference(item)
        variant = self.art.with_name(self.id + '.' + item['artwork_variant'])
        server.custom_artwork_post(self.stop_before_setter('logo', PNG))
        self.upload('logo')
        self.reset('logo')
        self.assertTrue(list(variant.glob('kept-*/logo.original')))
        saved = snapshot_tree(variant)
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([{**row, 'launch_options': '--third'}]))
        self.refresh_probe()
        request = dict(action='remove', id=self.id, headset=self.hid, import_ref=self.ref)
        with self.assertRaises(server.Failure):
            server.imported_action(request)
        server.imported_action(dict(request, forget_only=True))
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))
        self.assertEqual(snapshot_tree(variant), saved)

    def test_retargeted_link_blocks_removal(self):
        saved = self.retarget_link()
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        self.assertEqual(snapshot_tree(self.art), saved)
        self.assertFalse(self.cover.exists())

    def test_retargeted_link_after_probe_is_checked_on_frame(self):
        saved = self.retarget_link(refresh=False)
        with self.assertRaisesRegex(server.Failure, 'shortcut changed'):
            self.remove(headset=self.hid)
        self.assertEqual(snapshot_tree(self.art), saved)
        self.assertFalse(self.cover.exists())

    def test_retargeted_link_isolates_reimport(self):
        saved = self.retarget_link()
        self.remove(headset=self.hid, forget_only=True)
        self.refresh_probe()
        report = frame_existing.scan()
        self.select_reference(frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0])
        self.refresh_probe()
        self.assertEqual(server.custom_artwork_status(self.query)['custom_slots'], [])
        server.imported_action(dict(action='remove', id=self.id, headset=self.hid, import_ref=self.ref))
        self.assertEqual(snapshot_tree(self.art), saved)
        self.assertEqual(Path(self.icon).read_bytes(), OTHER_PNG)
        self.assertFalse(self.cover.exists())

    def save_other_shortcut_icon(self, icon):
        rows = [s for s in self.probe['vdf_shortcuts']['111111'] if s['appid'] in (APP, 3200000103)]
        self.assertEqual([r['appid'] for r in rows], [APP, 3200000103])
        raw = build_shortcuts_vdf(rows)
        self.hs['acct1_vdf'].write_bytes(raw[:-3] + _vdf_str('icon', str(icon)) + raw[-3:])
        self.refresh_probe()

    def test_forgotten_sibling_icon_preserves_copy_without_pinning_grid(self):
        self.check_forgotten_sibling('saved')

    def test_forgotten_sibling_interrupted_before_first_icon_setter(self):
        self.check_forgotten_sibling('interrupted')

    def test_forgotten_sibling_rejected_reset_can_restore_copy(self):
        self.check_forgotten_sibling('rejected')

    def test_forgotten_sibling_queued_reset_still_protects_grid(self):
        self.check_forgotten_sibling('queued')

    def test_forgotten_sibling_queued_copy_does_not_pin_grid(self):
        self.check_forgotten_sibling('queued_copy')

    def test_forgotten_sibling_missing_file_survives_grid_reuse(self):
        self.check_forgotten_sibling('missing')

    def test_forgotten_sibling_rejected_restore_with_missing_file(self):
        self.check_forgotten_sibling('rejected_missing')

    def check_forgotten_sibling(self, stage):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        self.save_other_shortcut_icon(logo)
        report = frame_existing.scan()
        sibling = next(c for c in report['candidates'] if c['launcher'].get('appid') == 3200000103)
        item = frame_existing.import_selected(report['scan_token'], [sibling['id']])['imported'][0]
        sibling_art = self.art.parent / item['id']
        evaluate = self.evaluate

        def other(js, timeout=None):
            if stage == 'interrupted' and (sibling_art / 'icon.original').exists() and 'return typeof d.strShortcutIcon' in js:
                self.icon = self.old_icon
            return evaluate(js.replace('const id = 3200000103;', f'const id = {APP};'), timeout)

        self.icon = str(logo)
        with patch.object(self, 'evaluate', side_effect=other):
            with self.assertRaisesRegex(server.Failure, 'changed') if stage == 'interrupted' else contextlib.nullcontext():
                server.custom_artwork_upload('imported', item['id'], 'icon', OTHER_PNG, self.hid, item['import_ref'])
        managed = self.icon
        self.save_other_shortcut_icon(managed)
        if stage == 'queued_copy':
            self.icon = self.old_icon
            self.upload('logo', OTHER_PNG)
            self.icon = managed
        if stage.startswith(('rejected', 'queued')):
            def fail(js, timeout=None):
                if 'SetShortcutIcon' in js:
                    raise SystemExit('Rejected') if stage.startswith('rejected') else TimeoutError()
                return other(js, timeout)

            with patch.object(self, 'evaluate', side_effect=fail), self.assertRaises(server.Failure):
                server.imported_action(dict(action='remove', id=item['id'], headset=self.hid, import_ref=item['import_ref']))
            state = json.loads((sibling_art / 'icon.json').read_bytes())
            self.assertTrue(state['restoring'])
            if stage == 'queued_copy':
                queued = sibling_art / state['icon_copy']
                self.assertEqual(state['after'][0], str(queued))
                self.assertEqual(queued.read_bytes(), PNG)
        both = self.hs['acct1_vdf'].read_bytes()
        self.icon = self.old_icon
        self.save_icon(self.icon)
        self.refresh_probe()
        server.imported_action(dict(action='remove', id=item['id'], headset=self.hid,
                                    import_ref=item['import_ref'], forget_only=True))
        self.refresh_probe()
        if stage == 'queued':
            with self.assertRaisesRegex(server.Failure, 'icon'):
                self.reset('logo')
            self.assertEqual(logo.read_bytes(), PNG)
            return
        missing = stage.endswith('missing')
        if missing:
            logo.unlink()
            self.reset('logo')
        self.upload('logo', PNG if stage == 'queued_copy' else OTHER_PNG)
        self.reset('logo')
        self.assertFalse(logo.exists())
        self.upload('logo', OTHER_PNG)
        self.remove(headset=self.hid)
        self.assertIn(str(logo), [json.loads(p.read_bytes()) for p in sibling_art.rglob('icon.original')])
        self.assertEqual([p.read_bytes() for p in sibling_art.rglob('icon-*.png')], [] if missing else [PNG])
        if stage == 'queued_copy':
            self.assertEqual(queued.read_bytes(), PNG)
            self.assertEqual(json.loads((sibling_art / 'icon.json').read_bytes()), state)
            managed = str(queued)
        self.assertEqual(Path(managed).read_bytes(), PNG if stage in ('interrupted', 'queued_copy') else OTHER_PNG)
        # A second client can still have this reference. Recover its image
        # even after the old grid path has been reused by another game.
        logo.write_bytes(OTHER_PNG)
        self.hs['acct1_vdf'].write_bytes(both)
        self.refresh_probe()
        report = frame_existing.scan()
        item = frame_existing.import_selected(report['scan_token'], [sibling['id']])['imported'][0]
        self.icon = managed
        with patch.object(self, 'evaluate', side_effect=other):
            server.imported_action(dict(action='remove', id=item['id'], headset=self.hid, import_ref=item['import_ref']))
        if missing:
            self.assertEqual(self.icon, '')
            marker, = sibling_art.glob('kept-*/icon.missing')
            self.assertEqual(json.loads((marker.parent / 'icon.original').read_bytes()), str(logo))
        else:
            self.assertEqual(Path(self.icon).read_bytes(), PNG)
        if stage == 'interrupted':
            self.assertEqual(self.icon, self.old_icon)
        self.assertEqual(logo.read_bytes(), OTHER_PNG)

    def test_other_shortcut_icon_blocks_logo_clear(self):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        self.save_other_shortcut_icon(logo)
        with self.assertRaisesRegex(server.Failure, 'icon'):
            self.remove(headset=self.hid)
        self.assertEqual(logo.read_bytes(), PNG)
        self.assertTrue((self.art / 'logo.original').exists())
        self.save_other_shortcut_icon(self.old_icon)
        self.remove(headset=self.hid)
        self.assertFalse(logo.exists())

    def test_unsaved_other_shortcut_icon_blocks_logo_clear(self):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        evaluate = self.evaluate

        def live(js, timeout=None):
            if 'return liveIcons;' in js:
                return [[3200000103, str(logo)]]
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=live), self.assertRaisesRegex(server.Failure, 'icon'):
            self.remove(headset=self.hid)
        self.assertEqual(logo.read_bytes(), PNG)
        self.assertTrue((self.art / 'logo.original').exists())

    def test_other_shortcut_icon_survives_managed_cleanup(self):
        self.upload('icon', OTHER_PNG)
        icon = Path(self.icon)
        self.save_other_shortcut_icon(icon)
        self.remove(headset=self.hid)
        self.assertEqual(self.icon, self.old_icon)
        self.assertEqual(icon.read_bytes(), OTHER_PNG)

    def test_manual_icon_after_recovery_wins(self):
        self.upload('icon', OTHER_PNG)
        first = self.icon
        evaluate = self.evaluate

        def interrupt(js, timeout=None):
            result = evaluate(js, timeout)
            if 'SetShortcutIcon' in js:
                raise KeyboardInterrupt
            return result

        with patch.object(self, 'evaluate', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.upload('icon', PNG)
        self.save_icon(self.icon)
        self.refresh_probe()
        server.custom_artwork_status(self.query)
        self.assertNotIn('pending', json.loads((self.art / 'icon.json').read_bytes()))
        self.icon = first
        self.save_icon(first)
        self.refresh_probe()
        self.assertEqual(server.custom_artwork_image(self.query + '&slot=icon'), (OTHER_PNG, 'image/png'))
        self.remove(headset=self.hid)
        self.assertEqual(self.icon, first)
        self.assertEqual(Path(first).read_bytes(), OTHER_PNG)

    def test_archived_managed_original_survives_reuse(self):
        self.upload('icon', OTHER_PNG)
        first = self.icon
        server.custom_artwork_post(self.stop_before_setter('icon', PNG))
        self.stop_before_setter('icon', PNG)
        self.icon = ''
        self.save_icon('')
        self.refresh_probe()
        server.custom_artwork_post(self.keep_request('icon'))
        self.assertIn(first, [json.loads(p.read_bytes()) for p in self.art.glob('kept-*/icon.original')])
        self.upload('icon', OTHER_PNG)
        self.reset('icon')
        self.assertEqual(self.icon, '')
        self.assertEqual(Path(first).read_bytes(), OTHER_PNG)

    def test_steam_edit_during_icon_lookup_blocks_clear(self):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        self.refresh_probe()
        evaluate = self.evaluate

        def edit(js, timeout=None):
            if 'strShortcutIcon' in js:
                logo.write_bytes(OTHER_PNG)
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=edit), self.assertRaisesRegex(server.Failure, 'changed'):
            self.remove(headset=self.hid)
        self.assertEqual(logo.read_bytes(), OTHER_PNG)
        self.assertTrue((self.art / 'logo.original').exists())
        self.remove(headset=self.hid)
        self.assertEqual(logo.read_bytes(), OTHER_PNG)

    def test_steam_edit_during_launcher_lookup_blocks_clear(self):
        self.check_delayed_launcher('clear')

    def test_steam_edit_during_launcher_lookup_blocks_replacement(self):
        self.check_delayed_launcher('replace')

    def test_delayed_launcher_allows_unchanged_logo_replacement_and_clear(self):
        self.check_delayed_launcher('unchanged')

    def test_last_lookup_protects_new_icon_before_clear(self):
        self.check_delayed_launcher('clear', 'icon')

    def test_last_lookup_protects_new_icon_before_replace(self):
        self.check_delayed_launcher('replace', 'icon')

    def test_last_lookup_protects_new_apk_before_clear(self):
        self.check_delayed_launcher('clear', 'apk')

    def test_last_lookup_protects_new_apk_before_replace(self):
        self.check_delayed_launcher('replace', 'apk')

    def test_last_lookup_protects_retargeted_executable(self):
        self.check_delayed_launcher('clear', 'target')

    def test_prepared_operation_rechecks_live_icon_at_dispatch(self):
        self.check_delayed_launcher('replace', 'dispatch')

    def test_uncached_icon_second_callback_blocks_clear(self):
        self.check_delayed_launcher('clear', 'overlap_sync')

    def test_uncached_icon_late_callback_blocks_replace(self):
        self.check_delayed_launcher('replace', 'overlap_late')

    def test_uncached_icon_change_at_dispatch_blocks_clear(self):
        self.check_delayed_launcher('clear', 'overlap_dispatch')

    def test_uncached_primary_icon_change_blocks_replace(self):
        self.check_delayed_launcher('replace', 'overlap_primary')

    def test_uncached_icon_incomplete_update_blocks_clear(self):
        self.check_delayed_launcher('clear', 'overlap_incomplete')

    def test_cached_icon_evicted_during_sibling_lookups_blocks_clear(self):
        self.check_delayed_launcher('clear', 'overlap_evicted')

    def test_uncached_icon_cancel_releases_registrations(self):
        self.check_delayed_launcher('replace', 'overlap_cancel')

    def test_unchanged_uncached_icons_allow_replace_and_clear(self):
        self.check_delayed_launcher('unchanged', 'overlap')

    def test_unchanged_uncached_icons_allow_direct_remove(self):
        self.check_delayed_launcher('unchanged', 'overlap_scan')

    @contextlib.contextmanager
    def during_account_scan(self, edit):
        # Trigger the edit while resolving an inactive account's icon, after
        # the active VDF was read. Avoid racing a timer against disk speed.
        config = self.hs['acct1_vdf'].parents[2] / '222222/config'
        config.mkdir(parents=True, exist_ok=True)
        marker = config / 'inactive.png'
        raw = build_shortcuts_vdf([dict(appid=3200000123, name='Other', exe='other')])
        (config / 'shortcuts.vdf').write_bytes(raw[:-3] + _vdf_str('icon', str(marker)) + raw[-3:])
        resolve = Path.resolve
        edited = False

        def delayed(path, *args, **kwargs):
            nonlocal edited
            if path == marker and not edited:
                edited = True
                edit()
            return resolve(path, *args, **kwargs)

        with patch.object(Path, 'resolve', delayed):
            yield
        self.assertTrue(edited)

    def test_saved_icon_during_account_scan_blocks_remove(self):
        self.check_saved_during_scan(remove=True, direct=False)

    def test_saved_icon_during_account_scan_blocks_reset(self):
        self.check_saved_during_scan(remove=False, direct=False)

    def test_saved_icon_during_account_scan_blocks_direct_remove(self):
        self.check_saved_during_scan(remove=True, direct=True)

    def test_saved_icon_during_account_scan_blocks_direct_reset(self):
        self.check_saved_during_scan(remove=False, direct=True)

    def check_saved_during_scan(self, *, remove, direct):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        if direct:
            logo.with_suffix('.jpg').write_bytes(JPG)
        self.save_other_shortcut_icon(self.old_icon)
        vdf = self.hs['acct1_vdf']
        original = vdf.read_bytes()
        updated = original.replace(_vdf_str('icon', self.old_icon), _vdf_str('icon', str(logo)))

        def select():
            self.assertTrue(logo.exists())
            if remove:
                vdf.with_suffix('.new').write_bytes(updated)
                vdf.with_suffix('.new').replace(vdf)
            else:
                vdf.write_bytes(updated)

        def change():
            if remove:
                self.remove(headset=self.hid)
            else:
                self.reset('logo')

        with self.during_account_scan(select), self.assertRaisesRegex(server.Failure, 'icon|changed'):
            change()
        self.assertEqual(vdf.read_bytes(), updated)
        self.assertEqual(logo.read_bytes(), PNG)
        self.assertTrue((self.art / 'logo.original').exists())
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        vdf.write_bytes(original)
        change()
        self.assertFalse(logo.exists())
        if direct:
            self.assertEqual(logo.with_suffix('.jpg').read_bytes(), JPG)

    def test_incomplete_saved_map_blocks_cleanup_until_complete(self):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        self.save_other_shortcut_icon(self.old_icon)
        vdf = self.hs['acct1_vdf']
        original = vdf.read_bytes()
        for partial in (b'', b'\x08', original.split(_vdf_str('icon', self.old_icon))[0], original[:-1]):
            vdf.write_bytes(partial)
            with self.subTest(size=len(partial)), self.assertRaisesRegex(server.Failure, 'icon'):
                self.remove(headset=self.hid)
            self.assertEqual(logo.read_bytes(), PNG)
            self.assertTrue((self.art / 'logo.original').exists())
            self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        vdf.write_bytes(original)
        self.remove(headset=self.hid)
        self.assertFalse(logo.exists())

    def test_live_icon_during_account_scan_blocks_direct_reset(self):
        self.check_delayed_launcher('reset', 'overlap_scan_icon')

    def test_live_icon_during_account_scan_blocks_direct_remove(self):
        self.check_delayed_launcher('remove', 'overlap_scan_icon')

    def test_live_launcher_during_account_scan_blocks_direct_reset(self):
        self.check_delayed_launcher('reset', 'overlap_scan_launcher')

    def test_live_launcher_during_account_scan_blocks_direct_remove(self):
        self.check_delayed_launcher('remove', 'overlap_scan_launcher')

    def test_live_icon_during_final_scan_blocks_reset(self):
        self.check_delayed_launcher('reset', 'overlap_scan_final_icon')

    def test_live_icon_during_final_scan_blocks_remove(self):
        self.check_delayed_launcher('remove', 'overlap_scan_final_icon')

    def test_live_launcher_during_final_scan_blocks_reset(self):
        self.check_delayed_launcher('reset', 'overlap_scan_final_launcher')

    def test_live_launcher_during_final_scan_blocks_remove(self):
        self.check_delayed_launcher('remove', 'overlap_scan_final_launcher')

    def test_uncached_launcher_during_final_scan_blocks_remove(self):
        self.check_delayed_launcher('remove', 'overlap_scan_final_uncached')

    def test_live_icon_at_local_commit_rolls_back_reset(self):
        self.check_delayed_launcher('reset', 'overlap_scan_commit_icon')

    def test_live_launcher_at_local_commit_rolls_back_remove(self):
        self.check_delayed_launcher('remove', 'overlap_scan_commit_launcher')

    def test_new_image_at_local_commit_survives_rollback(self):
        self.check_delayed_launcher('remove', 'overlap_scan_commit_new_icon')

    def test_interrupted_staging_recovers_before_reset(self):
        self.check_staging_retry(remove=False, stop=True)

    def test_interrupted_staging_recovers_before_remove(self):
        self.check_staging_retry(remove=True, stop=True)

    def test_disk_full_staging_recovers_before_reset(self):
        self.check_staging_retry(remove=False, stop=False)

    def test_disk_full_staging_recovers_before_remove(self):
        self.check_staging_retry(remove=True, stop=False)

    def test_interrupted_staging_keeps_newer_steam_image(self):
        self.check_staging_retry(remove=True, stop=True, newer=True)

    def test_missing_staging_keeps_backup_until_recovery(self):
        self.check_staging_retry(remove=True, stop=False, missing=True)

    def test_confirmed_staging_finishes_cleanup_after_interruption(self):
        self.upload('logo')
        self.refresh_probe()
        logo = self.grid / f'{APP}_logo.png'
        logo.with_suffix('.jpg').write_bytes(JPG)
        rmdir = Path.rmdir

        def stop(path):
            if path.name.startswith('.frame-art-'):
                raise KeyboardInterrupt
            rmdir(path)

        with patch.object(Path, 'rmdir', stop), self.assertRaises(KeyboardInterrupt):
            self.reset('logo')
        self.assertFalse(logo.exists())
        self.remove(headset=self.hid)
        self.assertFalse(list(self.grid.glob('.frame-art-*')))
        self.assertEqual(logo.with_suffix('.jpg').read_bytes(), JPG)
        self.assertFalse(self.art.exists())

    def interrupt_move(self, path, change, *, stop):
        def stopped_worker(cmd, input, timeout):
            # Run the real Frame script in a disposable process. Exit after
            # the move, before Steam replies, bypassing all Python cleanup.
            script = input.replace('"/etc/machine-id"', repr(str(self.hs['etc'] / 'machine-id')))
            guard = f'''
def dispatch(js, timeout=None, before_call=None):
    if 'renderLibraryArtwork(' in js:
        return json.loads(js.rsplit('renderLibraryArtwork(', 1)[1][:-1])
    if before_call:
        before_call()
        if not Path({str(path)!r}).exists():
            os._exit(42)
    if 'SetCustomArtworkForApp' in js:
        Path({str(path.with_suffix('.jpg'))!r}).write_bytes(base64.b64decode({base64.b64encode(JPG)!r}))
    if 'return liveIcons;' in js:
        return [[{APP}, '']]
steam.evaluate = dispatch
'''
            script = script.replace('print(json.dumps(imported_artwork(', guard + 'print(json.dumps(imported_artwork(')
            worker = subprocess.run([sys.executable, '-'], input=script, text=True, capture_output=True, timeout=10)
            self.assertEqual(worker.returncode, 42, worker.stderr)
            raise frame_android.FrameError('Worker stopped')

        def reject(js, timeout=None):
            if not path.exists():
                raise SystemExit('A shortcut icon changed in Steam.')
            return evaluate(js, timeout)

        evaluate = self.evaluate
        full = OSError(errno.ENOSPC, 'Disk full')
        if stop:
            with patch.object(frame_android, 'ssh', side_effect=stopped_worker), self.assertRaises(server.Failure):
                change()
        else:
            with patch.object(self, 'evaluate', reject), patch('os.link', side_effect=full), self.assertRaises(server.Failure):
                change()
        self.assertFalse(path.exists())

    def test_interrupted_cover_upload_preserves_steam_clear_on_reset(self):
        self.check_cover_recovery(remove=False, clear=True)

    def test_interrupted_cover_upload_preserves_steam_clear_on_remove(self):
        self.check_cover_recovery(remove=True, clear=True)

    def test_interrupted_cover_upload_preserves_new_jpeg_on_reset(self):
        self.check_cover_recovery(remove=False, clear=False)

    def test_interrupted_cover_upload_preserves_new_jpeg_on_remove(self):
        self.check_cover_recovery(remove=True, clear=False)

    def check_cover_recovery(self, *, remove, clear):
        self.interrupt_move(self.cover, lambda: self.upload('grid', JPG), stop=True)
        jpeg = self.cover.with_suffix('.jpg')
        self.assertEqual(jpeg.read_bytes(), JPG)
        personal = JPG[:2] + b'\xff\xfe\x00\x07Steam' + JPG[2:]
        if clear:
            jpeg.unlink()
        else:
            jpeg.write_bytes(personal)
        self.refresh_probe()
        server.custom_artwork_status(self.query)
        self.assertFalse(self.cover.exists())
        if remove:
            self.remove(headset=self.hid)
        else:
            self.reset('grid')
        self.assertFalse(self.cover.exists())
        self.assertEqual(jpeg.read_bytes() if jpeg.exists() else None, None if clear else personal)
        self.assertFalse(list(self.grid.glob('.frame-art-*')))

    def test_interrupted_logo_reset_preserves_later_clear(self):
        self.check_logo_clear(remove=False)

    def test_interrupted_logo_remove_preserves_later_clear(self):
        self.check_logo_clear(remove=True)

    def check_logo_clear(self, *, remove):
        logo = self.grid / f'{APP}_logo.png'
        logo.write_bytes(PNG)
        self.upload('logo', OTHER_PNG)
        self.refresh_probe()
        jpeg = logo.with_suffix('.jpg')
        jpeg.write_bytes(JPG)
        change = (lambda: self.remove(headset=self.hid)) if remove else (lambda: self.reset('logo'))
        self.interrupt_move(logo, change, stop=True)
        jpeg.unlink()
        self.save_other_shortcut_icon(logo)
        with self.assertRaisesRegex(server.Failure, 'icon'):
            change()
        self.assertFalse(logo.exists())
        staged, = self.grid.glob('.frame-art-*/' + logo.name)
        self.assertEqual(staged.read_bytes(), OTHER_PNG)
        self.assertTrue((self.art / 'logo.original').exists())
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        self.save_other_shortcut_icon(self.old_icon)
        change()
        self.assertFalse(logo.exists())
        self.assertFalse(jpeg.exists())
        self.assertFalse(self.art.exists())

    def test_detached_icon_allows_steam_clear_after_interrupted_reset(self):
        self.check_detached_recovery(remove=False)

    def test_detached_icon_allows_steam_clear_after_interrupted_remove(self):
        self.check_detached_recovery(remove=True)

    def test_detached_icon_does_not_restore_old_logo_on_forget(self):
        self.check_detached_recovery(remove=True, forget=True)

    def check_detached_recovery(self, *, remove, forget=False):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        self.icon = str(logo)
        self.save_icon(self.icon)
        self.refresh_probe()
        self.upload('icon', OTHER_PNG)
        self.save_icon(self.icon)
        self.refresh_probe()
        jpeg = logo.with_suffix('.jpg')
        jpeg.write_bytes(JPG)
        change = (lambda: self.remove(headset=self.hid)) if remove else (lambda: self.reset('logo'))
        self.interrupt_move(logo, change, stop=True)
        saved = self.art / json.loads((self.art / 'icon.json').read_bytes())['icon_copy']
        self.assertEqual(saved.read_bytes(), PNG)
        if forget:
            row, = self.probe['vdf_shortcuts']['111111']
            self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([dict(row, launch_options='--changed')]))
            self.refresh_probe()
            self.remove(headset=self.hid, forget_only=True)
            self.refresh_probe()
            report = frame_existing.scan()
            self.select_reference(frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0])
            self.refresh_probe()
            self.assertEqual(server.custom_artwork_image(self.query + '&slot=logo'), (JPG, 'image/jpeg'))
        else:
            jpeg.unlink()
            self.refresh_probe()
            if remove:
                # Another shortcut still needs this path until its live
                # selection changes, even before Steam saves it to disk.
                icons = {APP: self.icon, 3200000103: str(logo)}
                with self.partial_details(icons), self.assertRaisesRegex(server.Failure, 'icon'):
                    server.custom_artwork_status(self.query)
                self.assertTrue((self.art / 'retiring').exists())
            server.custom_artwork_status(self.query)
            change()
            if not remove:
                self.reset('icon')
            self.assertEqual(self.icon, str(saved))
            self.assertFalse(jpeg.exists())
        self.assertEqual(saved.read_bytes(), PNG)
        self.assertFalse(logo.exists())
        self.assertFalse((self.art / 'retiring').exists())
        self.assertFalse(list(self.grid.glob('.frame-art-*')))

    def test_steam_replace_at_rename_survives_reset(self):
        self.check_rename_edit('replace', remove=False)

    def test_steam_replace_at_rename_survives_remove(self):
        self.check_rename_edit('replace', remove=True)

    def test_steam_write_at_rename_survives_reset(self):
        self.check_rename_edit('write', remove=False)

    def test_steam_write_at_rename_survives_remove(self):
        self.check_rename_edit('write', remove=True)

    def test_steam_clear_at_rename_survives_reset(self):
        self.check_rename_edit('clear', remove=False)

    def test_steam_clear_at_rename_survives_remove(self):
        self.check_rename_edit('clear', remove=True)

    def test_steam_replace_at_rename_recovers_after_disk_full(self):
        self.check_rename_edit('full', remove=False)

    def test_steam_replace_at_rename_keeps_later_same_path_choice(self):
        self.check_rename_edit('newer', remove=True)

    def check_rename_edit(self, edit, *, remove):
        self.upload('logo')
        logo = self.grid / f'{APP}_logo.png'
        jpeg = logo.with_suffix('.jpg')
        jpeg.write_bytes(JPG)
        self.refresh_probe()
        change = (lambda: self.remove(headset=self.hid)) if remove else (lambda: self.reset('logo'))
        rename = Path.rename

        def save(path, target):
            if path == logo and target.parent.name.startswith('.frame-art-'):
                if edit == 'clear':
                    logo.unlink()
                    jpeg.unlink()
                elif edit == 'write':
                    logo.write_bytes(OTHER_PNG)
                else:
                    incoming = self.grid / 'new.png'
                    incoming.write_bytes(OTHER_PNG)
                    incoming.replace(logo)
                    if edit == 'newer':
                        result = rename(path, target)
                        # Even an exact copy of the old override is Steam's now.
                        logo.write_bytes(PNG)
                        return result
            return rename(path, target)

        rollback = contextlib.nullcontext()
        if edit == 'full':
            rollback = patch('os.link', side_effect=OSError(errno.ENOSPC, 'Disk full'))
        with patch.object(Path, 'rename', save), rollback, self.assertRaises(server.Failure):
            change()
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        self.assertTrue((self.art / 'logo.original').exists())
        expected = {'clear': None, 'newer': PNG}.get(edit, OTHER_PNG)
        if edit == 'full':
            staged, = self.grid.glob('.frame-art-*/' + logo.name)
            self.assertEqual(staged.read_bytes(), OTHER_PNG)
            # A folder with the expected name alone cannot vouch for a
            # different image. The real staging directory can still return.
            moved = staged.parent.rename(self.grid / 'unavailable')
            staged.parent.mkdir()
            staged.write_bytes(PNG)
            with self.assertRaises(server.Failure):
                server.custom_artwork_status(self.query)
            self.assertFalse(logo.exists())
            self.assertEqual(staged.read_bytes(), PNG)
            staged.unlink()
            staged.parent.rmdir()
            moved.rename(staged.parent)
        else:
            self.assertEqual(logo.read_bytes() if logo.exists() else None, expected)
        self.refresh_probe()
        server.custom_artwork_status(self.query)
        self.assertEqual(logo.read_bytes() if logo.exists() else None, expected)
        change()
        self.assertEqual(logo.read_bytes() if logo.exists() else None, expected)
        if edit == 'newer':
            backup, = self.art.glob('kept-*/' + logo.name)
            self.assertEqual(backup.read_bytes(), OTHER_PNG)
        self.assertEqual(jpeg.read_bytes() if jpeg.exists() else None, None if edit == 'clear' else JPG)
        self.assertFalse((self.art / 'retiring').exists())
        self.assertFalse(list(self.grid.glob('.frame-art-*')))
        self.assertEqual(bool(frame_existing.saved_items_for(headset_id=self.hid)), not remove)

    def test_changed_options_repair_interrupted_reset(self):
        self.check_changed_recovery(remove=False, stop=True)

    def test_changed_options_repair_interrupted_remove(self):
        self.check_changed_recovery(remove=True, stop=True)

    def test_changed_options_repair_disk_full_reset(self):
        self.check_changed_recovery(remove=False, stop=False)

    def test_changed_options_repair_disk_full_remove(self):
        self.check_changed_recovery(remove=True, stop=False)

    def test_changed_options_repair_keeps_new_file(self):
        self.check_changed_recovery(remove=True, stop=True, newer=True)

    def test_changed_options_repair_does_not_apply_unreferenced_image(self):
        self.check_changed_recovery(remove=False, stop=True, referenced=False)

    def test_changed_options_repair_checks_unsaved_sibling_icon(self):
        self.upload('logo')
        self.refresh_probe()
        logo = self.grid / f'{APP}_logo.png'
        logo.with_suffix('.jpg').write_bytes(JPG)
        self.interrupt_move(logo, lambda: self.reset('logo'), stop=True)
        row = next(s for s in self.probe['vdf_shortcuts']['111111'] if s['appid'] == APP)
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([dict(row, launch_options='--changed')]))
        self.refresh_probe()
        with self.partial_details({APP: '', 3200000103: str(logo)}):
            self.remove(headset=self.hid, forget_only=True)
        self.assertEqual(logo.read_bytes(), PNG)
        self.assertTrue((self.art / 'logo.original').exists())

    def check_changed_recovery(self, *, remove, stop, newer=False, referenced=True):
        self.upload('logo')
        self.refresh_probe()
        logo = self.grid / f'{APP}_logo.png'
        logo.with_suffix('.jpg').write_bytes(JPG)
        change = (lambda: self.remove(headset=self.hid)) if remove else (lambda: self.reset('logo'))
        self.interrupt_move(logo, change, stop=stop)
        rows = [s for s in self.probe['vdf_shortcuts']['111111'] if s['appid'] in (APP, 3200000103)]
        raw = build_shortcuts_vdf([dict(rows[0], launch_options='--changed'), rows[1]])
        self.hs['acct1_vdf'].write_bytes(raw[:-3] + _vdf_str('icon', str(logo)) + raw[-3:] if referenced else raw)
        if newer:
            logo.write_bytes(OTHER_PNG)
        self.refresh_probe()
        if stop:
            marker = self.art / 'launcher'
            signature = marker.read_bytes()
            marker.write_bytes(b'0' * 64)
            with self.assertRaises(server.Failure):
                self.remove(headset=self.hid, forget_only=True)
            self.assertTrue((self.art / 'retiring').exists())
            marker.write_bytes(signature)
            with self.assertRaises(server.Failure):
                server.custom_artwork_status(self.query)
            with self.assertRaises(server.Failure):
                change()
        else:
            with patch('os.link', side_effect=OSError(errno.ENOSPC, 'Disk full')), self.assertRaises(server.Failure):
                self.remove(headset=self.hid, forget_only=True)
            self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        self.remove(headset=self.hid, forget_only=True)
        self.refresh_probe()
        report = frame_existing.scan()
        self.select_reference(frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0])
        self.refresh_probe()
        self.assertEqual(server.custom_artwork_status(self.query)['custom_slots'], [])
        self.assertEqual(logo.read_bytes() if logo.exists() else None,
                         OTHER_PNG if newer else PNG if referenced else None)
        self.assertEqual(logo.with_suffix('.jpg').read_bytes(), JPG)
        self.assertTrue((self.art / 'logo.original').exists())
        self.assertFalse((self.art / 'retiring').exists())
        self.assertFalse(list(self.grid.glob('.frame-art-*')))

    def check_staging_retry(self, *, remove, stop, newer=False, missing=False):
        self.upload('logo')
        self.refresh_probe()
        logo = self.grid / f'{APP}_logo.png'
        jpeg = logo.with_suffix('.jpg')
        jpeg.write_bytes(JPG)
        saved = snapshot_tree(self.art)

        def change():
            if remove:
                self.remove(headset=self.hid)
            else:
                self.reset('logo')

        self.interrupt_move(logo, change, stop=stop)
        full = OSError(errno.ENOSPC, 'Disk full')
        self.save_other_shortcut_icon(logo)
        if newer:
            logo.write_bytes(OTHER_PNG)
        else:
            if missing:
                folder, = self.grid.glob('.frame-art-*')
                moved = folder.rename(self.grid / 'unavailable')
                with self.assertRaises(server.Failure):
                    change()
                moved.rename(folder)
            with patch('os.link', side_effect=full), self.assertRaises(server.Failure):
                change()
            self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
            self.assertTrue((self.art / 'logo.original').exists())
            if remove:
                # An interrupted rollback may have already linked the image.
                if not stop:
                    staged, = self.grid.glob('.frame-art-*/' + logo.name)
                    os.link(staged, logo)
                server.custom_artwork_status(self.query)
            with self.assertRaisesRegex(server.Failure, 'icon'):
                change()
            self.assertEqual(logo.read_bytes(), PNG)
            self.assertEqual(snapshot_tree(self.art), saved)
            self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
            self.save_other_shortcut_icon(self.old_icon)
        change()
        self.assertEqual(logo.read_bytes() if logo.exists() else None, OTHER_PNG if newer else None)
        self.assertEqual(jpeg.read_bytes(), JPG)
        self.assertFalse(list(self.grid.glob('.frame-art-*')))
        self.assertFalse(self.art.exists())
        self.assertEqual(bool(frame_existing.saved_items_for(headset_id=self.hid)), not remove)

    def check_delayed_launcher(self, action, change='image'):
        from test_frame_existing import make_test_apk
        overlap = change.startswith('overlap')
        if overlap:
            rows = [s for s in self.probe['vdf_shortcuts']['111111'] if s['appid'] in (APP, 3200000103, 3200000105)]
            self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf(rows))
        else:
            self.save_icon(self.old_icon)
        self.refresh_probe()
        logo = self.grid / f'{APP}_logo.png'
        folder = self.hs['ext_and_dir']
        cached = dict(strShortcutExe=f'"{folder}/run-lepton.sh"', strShortcutStartDir=f'"{folder}"', strShortcutIcon=self.icon)
        # Exercise the actual CDP exchanges, with Node's in-process inspector
        # standing in for Chromium. Steam saves a personal logo mid-lookup.
        program = """
        const fs = require('fs'), session = new (require('inspector').Session)();
        const [logo, image, details, change, folder] = process.argv.slice(1), cached = JSON.parse(details);
        session.connect();
        globalThis.loginStore = {accountID:111111};
        globalThis.appStore = {allApps:[{appid:3200000101,app_type:1073741824}]};
        const overlap = change.startsWith('overlap'), listeners = new Set();
        if (overlap) {
          if (!change.startsWith('overlap_scan') || change.endsWith('_uncached')) delete cached.strShortcutIcon;
          cached.strLaunchOptions = '';
          for (const appid of [3200000103,3200000105]) appStore.allApps.push({appid,app_type:1073741824});
        }
        let fastCache = change === 'overlap_evicted' ? {strShortcutIcon:''} : undefined;
        globalThis.appDetailsStore = {GetAppDetails: id => id === 3200000101 ? cached : id === 3200000103 ? fastCache : undefined};
        function select() {
          for (const listener of listeners) if (listener.id === 3200000103) listener.cb({strShortcutIcon:logo});
        }
        // Learn the last registration from the first, successful upload so
        // edits still hit that wait if the number of detail queries changes.
        let preparing = false, lookup = 0, last = 0;
        globalThis.SteamClient = {Apps:{RegisterForAppDetails(id,cb) {
          if (preparing) ++lookup;
          if (overlap) {
            const listener = {id,cb}; listeners.add(listener);
            const editing = last && preparing;
            if (editing && id === 3200000105 && change === 'overlap_evicted') setTimeout(() => fastCache = undefined, 20);
            setTimeout(() => {
              if (!listeners.has(listener)) return;
              cb({...cached, strShortcutIcon:''});
              if (editing && id === 3200000101 && change === 'overlap_primary')
                setTimeout(() => { if (listeners.has(listener)) cb({...cached, strShortcutIcon:logo}); }, 20);
              if (editing && id === 3200000103) {
                if (change === 'overlap_incomplete') cb({});
                if (change === 'overlap_sync') select();
                if (change === 'overlap_late') setTimeout(select, 20);
                if (change === 'overlap_cancel') fs.copyFileSync(image, logo);
              }
            }, editing && id === 3200000105 ? 80 : 2);
            return {unregister() {listeners.delete(listener)}};
          }
          const editing = last && preparing && (change === 'image' ? lookup === 1 : lookup === last);
          if (editing) setTimeout(() => {
            if (change === 'image' && image) fs.copyFileSync(image, logo);
            if (change === 'icon') cached.strShortcutIcon = logo;
            if (change === 'apk') fs.copyFileSync(folder+'/new.bin',folder+'/player.apk');
            if (change === 'target') {
              fs.renameSync(folder+'/run-lepton.sh',folder+'/other.sh');
              fs.symlinkSync('other.sh',folder+'/run-lepton.sh');
            }
          }, 5);
          setTimeout(() => cb({...cached,strLaunchOptions:''}), editing ? 40 : 1);
          return {unregister(){}};
        }, ClearCustomArtworkForApp() {fs.unlinkSync(logo)},
           SetCustomArtworkForApp(id, data) {fs.writeFileSync(logo, Buffer.from(data,'base64'))}}};
        require('readline').createInterface({input:process.stdin}).on('line', line => {
          const {id,method,params} = JSON.parse(line);
          if (/CustomArtworkForApp/.test(params.expression)) {preparing = true; lookup = 0;}
          if (method === 'count') return console.log(listeners.size);
          if (method === 'restore') { cached.strLaunchOptions = ''; return console.log(listeners.size); }
          if (method === 'edit') {
            if (change.endsWith('_icon')) select();
            else if (change.endsWith('_uncached')) {
              for (const listener of listeners) if (listener.id === 3200000101)
                listener.cb({...cached,strShortcutIcon:'',strLaunchOptions:'--another'});
            } else cached.strLaunchOptions = '--another';
            return console.log(listeners.size);
          }
          if (method === 'Runtime.callFunctionOn' && params.functionDeclaration.includes('return this()')) {
            if (last && change === 'overlap_dispatch') select();
            if (last && change === 'dispatch') cached.strShortcutIcon = logo;
            last = lookup;
            preparing = false;
          }
          session.post(method,params,(error,result) => console.log(JSON.stringify(error ? {id,error} : {id,result})));
        });
        """
        image = ROOT / 'site/public/apple-touch-icon.png' if action != 'unchanged' else ''
        if change == 'apk':
            (folder / 'new.bin').write_bytes(make_test_apk('org.external.different'))
        with subprocess.Popen(['node', '-e', program, str(logo), str(image), json.dumps(cached), change, str(folder)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as node:
            def check_released():
                print('{"method":"count","params":{}}', file=node.stdin, flush=True)
                self.assertEqual(node.stdout.readline().strip(), '0')

            class Inspector:
                def send(self, message):
                    if ('_commit_' in change and 'return this()' in message and logo.with_suffix('.jpg').exists()
                            and not logo.exists() and not active):
                        edit()
                    print(message, file=node.stdin, flush=True)

                def recv(self):
                    return node.stdout.readline()

                def close(self):
                    pass

            def setup(steam):
                steam.target_ws = lambda: None
                steam.WS = lambda *args: Inspector()
                evaluate = steam.evaluate
                steam.evaluate = lambda js, **kw: self.evaluate(js) if 'renderLibraryArtwork(' in js else evaluate(js, **kw)

            active = []
            with patch.object(self, 'setup_steam', side_effect=setup):
                self.upload('logo')
                self.refresh_probe()
                if action == 'unchanged':
                    self.upload('logo', OTHER_PNG)
                    self.assertEqual(logo.read_bytes(), OTHER_PNG)
                    if change == 'overlap_scan':
                        logo.with_suffix('.jpg').write_bytes(JPG)
                    self.remove(headset=self.hid)
                    self.assertFalse(logo.exists())
                    if change == 'overlap_scan':
                        self.assertEqual(logo.with_suffix('.jpg').read_bytes(), JPG)
                    check_released()
                    return

                def edit():
                    self.assertEqual(logo.exists(), '_commit_' not in change)
                    if change == 'overlap_scan_commit_new_icon':
                        logo.write_bytes(OTHER_PNG)
                    print('{"method":"edit","params":{}}', file=node.stdin, flush=True)
                    active.append(int(node.stdout.readline()))

                direct = action in ('remove', 'reset')
                if direct:
                    logo.with_suffix('.jpg').write_bytes(JPG)
                # After resolving all icons, the grid hash check scans the APK
                # directory once, then the final target check scans it again.
                scans = []
                listdir = os.listdir

                def scan_folder(path):
                    entries = listdir(path)
                    if scans and str(path) == str(folder):
                        scans.append(path)
                        if len(scans) == 3:
                            edit()
                    return entries

                with contextlib.ExitStack() as stack, self.assertRaisesRegex(server.Failure, 'changed|icon|shortcut'):
                    if '_final_' in change:
                        stack.enter_context(self.during_account_scan(lambda: scans.append('ready')))
                        stack.enter_context(patch('os.listdir', scan_folder))
                    elif direct and '_commit_' not in change:
                        stack.enter_context(self.during_account_scan(edit))
                    if action in ('clear', 'remove'):
                        self.remove(headset=self.hid)
                    elif action == 'reset':
                        self.reset('logo')
                    else:
                        self.upload('logo', (ROOT / 'site/public/favicon.png').read_bytes())
                check_released()
                if direct:
                    self.assertEqual(active, [3 if change.endswith('_uncached') else 2])
                    newer = change == 'overlap_scan_commit_new_icon'
                    self.assertEqual(logo.read_bytes(), OTHER_PNG if newer else PNG)
                    self.assertFalse(list(self.grid.glob('.frame-art-*')))
                    self.assertTrue((self.art / 'logo.original').exists())
                    self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
                    print('{"method":"restore","params":{}}', file=node.stdin, flush=True)
                    self.assertEqual(node.stdout.readline().strip(), '0')
                    if action == 'remove':
                        self.remove(headset=self.hid)
                    else:
                        self.reset('logo')
                    check_released()
                    if newer:
                        self.assertEqual(logo.read_bytes(), OTHER_PNG)
                    else:
                        self.assertFalse(logo.exists())
                    self.assertFalse(list(self.grid.glob('.frame-art-*')))
                    self.assertEqual(logo.with_suffix('.jpg').read_bytes(), JPG)
                    self.assertFalse((self.art / 'logo.original').exists())
                    self.assertEqual(bool(frame_existing.saved_items_for(headset_id=self.hid)), action == 'reset')
                    return
        self.assertEqual(logo.read_bytes(), OTHER_PNG if change in ('image', 'overlap_cancel') else PNG)
        self.assertTrue((self.art / 'logo.original').exists())
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        if change == 'image':
            self.remove(headset=self.hid)
            self.assertEqual(logo.read_bytes(), OTHER_PNG)

    def test_steam_edit_during_journal_sync_blocks_restore(self):
        self.upload('grid', OTHER_PNG)
        saved = (self.art / 'grid.original').read_bytes()
        sync = os.fsync

        def edit(fd):
            sync(fd)
            self.cover.write_bytes(PNG + b'Steam')

        with patch('os.fsync', side_effect=edit), self.assertRaisesRegex(server.Failure, 'changed'):
            self.reset('grid')
        self.assertEqual(self.cover.read_bytes(), PNG + b'Steam')
        self.assertEqual((self.art / 'grid.original').read_bytes(), saved)
        self.reset('grid')
        self.assertEqual(self.cover.read_bytes(), PNG + b'Steam')

    def test_package_change_behind_same_launcher_isolates_forgotten_artwork(self):
        from test_frame_existing import make_test_apk
        self.upload('grid', JPG)
        self.upload('icon')
        icon = self.icon
        saved = snapshot_tree(self.art)
        (self.hs['ext_and_dir'] / 'player.apk').write_bytes(make_test_apk('org.external.otherplayer'))
        self.refresh_probe()
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        self.remove(headset=self.hid, forget_only=True)
        self.refresh_probe()
        report = frame_existing.scan()
        item = frame_existing.import_selected(report['scan_token'], [self.id])['items'][0]
        self.assertEqual(item['package'], 'org.external.otherplayer')
        self.select_reference(item)
        self.refresh_probe()
        self.assertEqual(server.custom_artwork_status(self.query)['custom_slots'], [])
        server.imported_action(dict(action='remove', id=self.id, headset=self.hid, import_ref=self.ref))
        self.assertEqual(snapshot_tree(self.art), saved)
        self.assertEqual(self.icon, icon)
        self.assertEqual(self.cover.with_suffix('.jpg').read_bytes(), JPG)

    def test_replacing_kept_icon_preserves_its_file_for_reset_and_removal(self):
        self.upload('icon')
        first = Path(self.icon)
        server.custom_artwork_post(self.stop_before_setter('icon', OTHER_PNG))
        for finish in (lambda: self.reset('icon'), lambda: self.remove(headset=self.hid)):
            self.upload('icon')
            self.upload('icon', OTHER_PNG)
            self.assertEqual(first.read_bytes(), PNG)
            first.unlink()
            with self.assertRaises(server.Failure):
                finish()
            self.assertTrue((self.art / 'icon.original').is_file())
            first.write_bytes(PNG)
            finish()
            self.assertEqual(self.icon, str(first))
            self.assertEqual(first.read_bytes(), PNG)

    def test_grid_changes_protect_live_and_saved_shortcut_icons(self):
        self.icon = f'"{self.cover}"'
        self.save_icon(self.icon)
        self.refresh_probe()
        for image in (JPG, OTHER_PNG):
            with self.assertRaisesRegex(server.Failure, 'icon'):
                self.upload('grid', image)
            self.assertEqual(self.cover.read_bytes(), PNG)
            self.assertFalse(self.cover.with_suffix('.jpg').exists())
        self.upload('icon', OTHER_PNG)
        with self.assertRaisesRegex(server.Failure, 'icon'):
            self.upload('grid', JPG)
        self.reset('icon')
        self.assertEqual(server.custom_artwork_image(self.query + '&slot=icon'), (PNG, 'image/png'))

    def test_new_manual_icon_blocks_clearing_its_logo_until_changed(self):
        self.upload('logo')
        self.icon = str(self.grid / f'{APP}_logo.png')
        self.save_icon(self.icon)
        self.refresh_probe()
        with self.assertRaisesRegex(server.Failure, 'icon'):
            self.remove(headset=self.hid)
        self.assertEqual(Path(self.icon).read_bytes(), PNG)
        self.assertTrue((self.art / 'logo.original').exists())
        self.icon = self.old_icon
        self.save_icon(self.icon)
        self.refresh_probe()
        self.remove(headset=self.hid)
        self.assertFalse((self.grid / f'{APP}_logo.png').exists())

    def test_keep_only_applies_to_reviewed_attempt_and_artwork(self):
        first = self.stop_before_setter('grid', OTHER_PNG)
        server.custom_artwork_post(first)
        second = self.stop_before_setter('grid', OTHER_PNG)
        saved = snapshot_tree(self.art)
        for stale in (first, {**second, 'keep_revision': None}):
            with self.assertRaises(server.Failure):
                server.custom_artwork_post(stale)
        self.cover.write_bytes(PNG + b'new choice')
        with self.assertRaises(server.Failure):
            server.custom_artwork_post(second)
        self.assertEqual(snapshot_tree(self.art), saved)
        server.custom_artwork_post(self.keep_request('grid'))
        self.assertEqual(self.cover.read_bytes(), PNG + b'new choice')

    def test_completed_short_save_cannot_hide_newer_jpeg_after_reset(self):
        logo = self.grid / f'{APP}_logo.png'
        evaluate = self.evaluate

        def truncated(js, timeout=None):
            if 'SetCustomArtworkForApp' in js:
                logo.write_bytes(OTHER_PNG[:100])
                return
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=truncated), self.assertRaises(server.Failure):
            self.upload('logo', OTHER_PNG)
        logo.with_suffix('.jpg').write_bytes(JPG)
        self.refresh_probe()
        self.reset('logo')
        self.assertFalse(logo.exists())
        self.assertEqual(server.custom_artwork_image(self.query + '&slot=logo'), (JPG, 'image/jpeg'))

    def test_all_slots_preview_replace_and_restore(self):
        initial = server.custom_artwork_status(self.query)
        self.assertEqual(initial["headset_id"], self.hid)
        self.assertFalse(self.art.exists())
        self.assertEqual(server.custom_artwork_image(self.query + "&slot=icon"), (PNG, "image/png"))
        for slot in ("grid", "wide", "hero", "logo", "icon"):
            result = self.upload(slot, JPG if slot == "grid" else PNG)
        self.assertEqual(result["custom_slots"], ["grid", "wide", "hero", "logo", "icon"])
        self.assertEqual(server.custom_artwork_image(self.query + "&slot=grid"), (JPG, "image/jpeg"))
        self.assertFalse(self.cover.exists())
        self.assertTrue(Path(self.icon).is_relative_to(self.art))
        self.upload("grid", PNG + b"second")
        self.assertNotIn("grid", self.reset("grid")["custom_slots"])
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.assertEqual(self.reset()["custom_slots"], [])
        self.assertEqual(list(self.grid.iterdir()), [self.cover])
        self.assertEqual(self.icon, self.old_icon)
        self.assertEqual(snapshot_tree(self.hs["ext_and_dir"]), self.before)
        self.assertFalse(self.art.exists())

    def test_newer_steam_choices_including_a_clear_win_on_removal(self):
        for slot in ("grid", "hero", "wide", "logo", "icon"):
            self.upload(slot, PNG + b"custom")
        self.cover.write_bytes(PNG + b"newer")
        (self.grid / f"{APP}_hero.png").unlink()
        self.icon = "new icon in Steam"
        self.refresh_probe()
        frame_existing.remove_reference(self.id, headset=self.hid, import_ref=self.ref)
        self.assertEqual(self.cover.read_bytes(), PNG + b"newer")
        self.assertEqual(list(self.grid.iterdir()), [self.cover])
        self.assertEqual(self.icon, "new icon in Steam")
        self.assertFalse(self.art.exists())
        self.assertEqual(frame_existing.saved_items_for(headset_id=self.hid), [])
        self.assertEqual(snapshot_tree(self.hs["ext_and_dir"]), self.before)

    def test_wrong_target_and_linked_paths_do_not_write(self):
        with self.assertRaises(server.Failure):
            server.custom_artwork_upload("imported", self.id, "grid", PNG, "a" * 16, self.ref)
        with self.assertRaises(server.Failure):
            server.custom_artwork_upload("imported", self.id, "grid", PNG, import_ref=self.ref)
        self.probe["cef"]["active_account"] = "222222"
        with self.assertRaises(server.Failure):
            self.upload("grid")
        self.probe["cef"]["active_account"] = "111111"
        self.art.parent.mkdir(parents=True)
        self.art.symlink_to(self.hs["ext_and_dir"])
        with self.assertRaises(server.Failure):
            self.upload("grid")
        self.assertEqual(snapshot_tree(self.hs["ext_and_dir"]), self.before)
        self.assertEqual(self.cover.read_bytes(), PNG)

    def test_reset_keeps_a_new_format_and_an_icon_edited_in_place(self):
        self.upload("grid", PNG + b"replacement")
        self.upload("icon")
        newer = self.grid / f"{APP}p.jpg"
        newer.write_bytes(JPG)
        Path(self.icon).write_bytes(PNG + b"personal edit")
        with self.assertRaisesRegex(server.Failure, "changed in Steam"):
            self.upload("grid")
        self.reset()
        self.assertEqual(newer.read_bytes(), JPG)
        self.assertFalse(self.cover.exists())
        self.assertEqual(Path(self.icon).read_bytes(), PNG + b"personal edit")

    def test_failure_during_restore_keeps_the_backup_and_reference_for_retry(self):
        self.upload("grid", PNG + b"replacement")
        self.probe["artwork_ids"] = [self.id]
        evaluate = self.evaluate

        def unavailable(js, timeout=None):
            if "SetCustomArtworkForApp" in js:
                raise SystemExit("Steam is unavailable")
            return evaluate(js, timeout)

        with patch.object(self, "evaluate", side_effect=unavailable):
            with self.assertRaisesRegex(frame_android.FrameError, "Steam is unavailable"):
                frame_existing.remove_reference(self.id, headset=self.hid, import_ref=self.ref)
        self.assertTrue(self.art.exists())
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        frame_existing.remove_reference(self.id, headset=self.hid, import_ref=self.ref)
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.assertFalse(self.art.exists())

    def save_icon(self, path):
        folder = self.hs["ext_and_dir"]
        shortcut = build_shortcuts_vdf([{"appid": APP, "name": "Importer", "exe": f'"{folder}/run-lepton.sh"',
                                         "start_dir": f'"{folder}"'}])
        self.hs["acct1_vdf"].write_bytes(shortcut[:-3] + _vdf_str("icon", path) + shortcut[-3:])

    def test_saved_vdf_alone_cannot_authorize_an_icon_write(self):
        original = '"' + self.old_icon + '"'
        self.save_icon(original)
        self.refresh_probe()
        with self.partial_details({APP: None}), self.assertRaisesRegex(server.Failure, 'icon'):
            self.upload('icon')
        self.assertFalse((self.art / 'icon.original').exists())
        self.icon = original
        self.upload('icon')
        self.upload('icon', PNG + b'second')
        self.reset('icon')
        self.assertEqual(self.icon, original)

    def remove(self, **options):
        self.probe["artwork_ids"] = [self.id]
        return server.imported_action({"action": "remove", "id": self.id, "import_ref": self.ref, **options})

    def test_removal_requires_the_details_headset(self):
        self.upload("grid", JPG)
        for options in ({"headset": "a" * 16}, {}):
            with self.subTest(options=options), self.assertRaises(server.Failure):
                self.remove(**options)
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        self.assertFalse(self.cover.exists())
        self.remove(headset=self.hid)
        self.assertEqual(self.cover.read_bytes(), PNG)

    def test_incomplete_cached_launcher_requires_verified_live_options(self):
        self.remove(headset=self.hid)
        exe = self.hs['heroic']
        row = {'appid': APP, 'name': 'First game', 'exe': f'"{exe}"', 'start_dir': f'"{exe.parent}"'}
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([row]))
        self.refresh_probe()
        report = frame_existing.scan()
        self.id = next(c['id'] for c in report['candidates'] if c['name'] == row['name'])
        self.select_reference(frame_existing.import_selected(report['scan_token'], [self.id])['imported'][0])
        server.custom_artwork_status(self.query)
        cached = dict(strShortcutExe=row['exe'], strShortcutStartDir=row['start_dir'])
        evaluate = self.evaluate

        def live(js, timeout=None):
            if 'renderLibraryArtwork(' in js:
                return evaluate(js, timeout)
            program = """
            const loginStore = {accountID:111111}, cached = DETAILS;
            const appStore = {allApps:[{appid:3200000101,app_type:1073741824}]};
            const appDetailsStore = {GetAppDetails: () => cached};
            const SteamClient = {Apps:{RegisterForAppDetails(id,cb) {
              cb({...cached,strShortcutIcon:'',...LIVE}); return {unregister(){}};
            }, SetCustomArtworkForApp() {console.log('called')}}};
            EXPR.then(value => typeof value === 'function' ? value() : value)
              .then(value => console.log(JSON.stringify(value ?? null))).catch(e=>console.log(e.message));
            """.replace('DETAILS', json.dumps(cached)).replace('LIVE', json.dumps(fields)).replace('EXPR', js)
            result = subprocess.run(['node'], input=program, text=True, capture_output=True, check=True).stdout.strip()
            if 'shortcut' in result:
                raise SystemExit(result)
            if 'called' in result:
                return evaluate(js, timeout)
            return json.loads(result)

        with patch.object(self, 'evaluate', side_effect=live):
            for fields in ({'strLaunchOptions': 'heroic://launch/legendary/SecondGame'}, {}):
                with self.subTest(fields=fields), self.assertRaisesRegex(server.Failure, 'shortcut'):
                    self.upload('grid', JPG)
            self.assertEqual(self.cover.read_bytes(), PNG)
            fields = {'strLaunchOptions': ''}
            self.upload('grid', JPG)
            self.assertEqual(self.cover.with_suffix('.jpg').read_bytes(), JPG)

    def test_guard_rechecks_launcher_in_setter(self):
        evaluate = self.evaluate

        def retarget(js, timeout=None):
            if "SetCustomArtworkForApp" in js:
                program = '''
                const loginStore = {accountID:111111};
                const appStore = {allApps:[{appid:3200000101, app_type:1073741824}]};
                const appDetailsStore = {GetAppDetails: () => details};
                const SteamClient = {Apps:{SetCustomArtworkForApp: () => console.log('called')}};
                let details = MATCH;
                EXPR.then(async set => {
                  await set();
                  details = {strShortcutExe:'/other', strShortcutStartDir:'/new'};
                  return set();
                }).catch(e => console.log(e.message));
                '''
                folder = self.hs["ext_and_dir"]
                match = {"strShortcutExe": f'"{folder}/run-lepton.sh"', "strShortcutStartDir": f'"{folder}"', "strLaunchOptions": "", "strShortcutIcon": ""}
                program = program.replace('MATCH', json.dumps(match)).replace('EXPR', js)
                output = subprocess.run(['node'], input=program, text=True, capture_output=True, check=True).stdout
                called, error = output.strip().splitlines()
                self.assertEqual(called, 'called')
                raise SystemExit(error)
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=retarget), self.assertRaisesRegex(server.Failure, 'shortcut'):
            self.upload('grid', JPG)
        self.assertEqual(self.cover.read_bytes(), PNG)

    def test_retarget_blocks_preview_and_restore_but_allows_explicit_forget(self):
        self.upload('grid', JPG)
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([{'appid': APP, 'name': 'Replacement', 'exe': '/other'}]))
        self.refresh_probe()
        with self.assertRaises(server.Failure):
            server.custom_artwork_image(self.query + '&slot=grid')
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        self.remove(headset=self.hid, forget_only=True)
        self.assertTrue((self.art / 'grid.original').exists())
        self.assertFalse(self.cover.exists())
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))

    def refresh_probe(self, cef=()):
        self.probe = run_probe_against_headset(self.hs, active_account='111111', steam_running=True, cef_shortcuts=cef)
        frame_existing.probe_frame.return_value = self.probe

    def test_missing_launcher_can_still_restore_the_same_shortcut(self):
        self.upload('grid', JPG)
        (self.hs['ext_and_dir'] / 'run-lepton.sh').unlink()
        self.refresh_probe()
        self.remove(headset=self.hid)
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.assertFalse(self.art.exists())

    def test_missing_shortcut_can_be_forgotten_without_losing_artwork(self):
        self.upload('grid', JPG)
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid, forget_only=True)
        self.hs['acct1_vdf'].unlink()
        self.refresh_probe()
        self.assertTrue(frame_existing.list_imported(force_probe=True)['items'][0]['can_forget'])
        self.remove(headset=self.hid, forget_only=True)
        self.assertTrue((self.art / 'grid.original').exists())
        self.assertFalse(self.cover.exists())
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))

    def test_retry_multi_format_restore(self):
        jpeg = self.cover.with_suffix('.jpg')
        jpeg.write_bytes(JPG + b'personal')
        self.upload('grid', JPG)
        evaluate = self.evaluate

        def interrupt(js, timeout=None):
            if 'SetCustomArtworkForApp' in js and self.cover.exists():
                raise SystemExit('interrupted')
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=interrupt), self.assertRaisesRegex(server.Failure, 'interrupted'):
            self.remove(headset=self.hid)
        self.remove(headset=self.hid)
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.assertEqual(jpeg.read_bytes(), JPG + b'personal')
        self.assertFalse(self.art.exists())

    def test_truncated_upload_restores_original(self):
        self.cover.unlink()
        jpeg = self.cover.with_suffix('.jpg')
        jpeg.write_bytes(JPG + b'personal')
        evaluate = self.evaluate

        def truncate(js, timeout=None):
            if 'SetCustomArtworkForApp' in js:
                jpeg.write_bytes(JPG[:100])
                return
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=truncate), self.assertRaisesRegex(server.Failure, 'saved'):
            self.upload('grid', JPG)
        self.remove(headset=self.hid)
        self.assertEqual(jpeg.read_bytes(), JPG + b'personal')

    def test_failed_repeat_upload_retains_ownership_of_previous_format(self):
        self.upload('logo')
        evaluate = self.evaluate

        def reject(js, timeout=None):
            if 'SetCustomArtworkForApp' in js:
                raise SystemExit('rejected')
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=reject), self.assertRaisesRegex(server.Failure, 'rejected'):
            self.upload('logo', PNG + b'second')
        newer = self.grid / f'{APP}_logo.jpg'
        newer.write_bytes(JPG)
        self.reset('logo')
        self.assertEqual(server.custom_artwork_image(self.query + '&slot=logo'), (JPG, 'image/jpeg'))
        self.assertFalse(newer.with_suffix('.png').exists())

    def test_quoted_icon_still_matches_owned_file(self):
        self.upload('icon')
        self.icon = '"' + self.icon + '"'
        self.reset('icon')
        self.assertEqual(self.icon, self.old_icon)

    def test_delayed_vdf_keeps_pending_icon_and_reference(self):
        self.save_icon(self.icon)
        evaluate = self.evaluate

        def stale(js, timeout=None):
            if 'return typeof d.strShortcutIcon' not in js or self.icon == self.old_icon:
                return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=stale), patch('time.sleep'):
            with self.assertRaisesRegex(server.Failure, 'icon'):
                self.upload('icon')
            with self.assertRaisesRegex(server.Failure, 'icon'):
                self.remove(headset=self.hid)
            self.assertTrue(Path(self.icon).exists())
            self.assertTrue((self.art / 'icon.original').exists())
            self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
            self.save_icon(self.icon)
        self.remove(headset=self.hid)
        self.assertEqual(self.icon, self.old_icon)

    def test_changed_options_can_be_forgotten_even_if_launch_still_works(self):
        self.upload("grid", JPG)
        self.upload("icon", PNG)
        old_path = self.icon
        row = next(s for s in self.probe["vdf_shortcuts"]["111111"] if s["appid"] == APP)
        self.hs["acct1_vdf"].write_bytes(build_shortcuts_vdf([{**row, "launch_options": "--different"}]))
        self.refresh_probe()
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        self.remove(headset=self.hid, forget_only=True)
        self.assertTrue((self.art / "grid.original").is_file())
        self.assertFalse(self.cover.exists())

        saved = snapshot_tree(self.art)
        self.refresh_probe()
        report = frame_existing.scan()
        result = frame_existing.import_selected(report["scan_token"], [self.id])
        self.assertEqual(result["imported"][0]["id"], self.id)
        self.select_reference(result["imported"][0])
        self.refresh_probe()
        self.assertEqual(server.custom_artwork_status(self.query)["custom_slots"], [])
        self.assertFalse(result["items"][0].get("can_forget"))
        self.upload("hero", JPG)
        self.upload("grid", PNG)
        self.upload("icon", PNG + b"new")
        self.refresh_probe()
        self.assertEqual(set(server.custom_artwork_status(self.query)["custom_slots"]), {"hero", "grid", "icon"})
        server.imported_action({"action": "remove", "id": self.id, "headset": self.hid, "import_ref": self.ref})
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))
        self.assertEqual(self.cover.with_suffix(".jpg").read_bytes(), JPG)
        self.assertFalse(self.cover.exists())
        self.assertFalse((self.grid / f"{APP}_hero.jpg").exists())
        self.assertEqual(self.icon, old_path)
        self.assertEqual(snapshot_tree(self.art), saved)
        self.assertEqual(list(self.art.parent.iterdir()), [self.art])

    def test_ambiguous_failed_write_keeps_backup_for_recovery(self):
        evaluate = self.evaluate

        def corrupt(js, timeout=None):
            if 'SetCustomArtworkForApp' in js:
                self.cover.write_bytes(b'unknown bytes')
                return
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=corrupt), self.assertRaises(server.Failure):
            self.upload('grid', PNG + b'replacement')
        self.assertEqual(server.custom_artwork_status(self.query)['custom_slots'], ['grid'])
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        self.assertTrue((self.art / 'grid.original').exists())
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        self.assertEqual(self.cover.read_bytes(), b'unknown bytes')

    def test_interrupted_cleanup_does_not_reapply_original_over_new_choice(self):
        self.upload('grid', JPG)
        # A reset was interrupted between retiring the journal and its backup.
        self.cover.with_suffix('.jpg').unlink()
        (self.art / 'grid.json').unlink()
        self.cover.write_bytes(PNG + b'newer')
        self.remove(headset=self.hid)
        self.assertEqual(self.cover.read_bytes(), PNG + b'newer')

    @contextlib.contextmanager
    def vdf_icon_client(self, reject_attempt):
        evaluate = self.evaluate
        attempts = []

        def use_vdf(js, timeout=None):
            if "SetShortcutIcon" in js:
                attempts.append(js)
                if len(attempts) == reject_attempt:
                    raise SystemExit("Steam unavailable")
            result = evaluate(js, timeout)
            if "SetShortcutIcon" in js:
                self.save_icon(self.icon)
            return result

        with patch.object(self, "evaluate", side_effect=use_vdf):
            yield attempts

    def test_vdf_icon_restore_can_retry_after_rejected_setter(self):
        original = '"' + self.old_icon + '"'
        self.save_icon(original)
        self.icon = original
        with self.vdf_icon_client(reject_attempt=2) as attempts:
            self.upload("icon")
            managed = Path(self.icon)
            with self.assertRaisesRegex(server.Failure, "Steam unavailable"):
                self.remove(headset=self.hid)
            self.assertEqual(managed.read_bytes(), PNG)
            self.assertEqual(json.loads((self.art / "icon.original").read_bytes()), original)
            self.refresh_probe()
            self.remove(headset=self.hid)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(self.icon, original)
        self.assertFalse(self.art.exists())
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))

    def reject_repeat_cover(self):
        self.upload("grid", JPG)
        evaluate = self.evaluate

        def reject(js, timeout=None):
            if "SetCustomArtworkForApp" in js:
                raise SystemExit("Steam unavailable")
            return evaluate(js, timeout)

        with patch.object(self, "evaluate", side_effect=reject), self.assertRaisesRegex(server.Failure, "Steam unavailable"):
            self.upload("grid", JPG + b"second")
        self.assertTrue((self.art / "grid.original").exists())
        return self.cover.with_suffix(".jpg")

    def test_steam_clear_after_rejected_repeat_survives_remove(self):
        jpeg = self.reject_repeat_cover()
        jpeg.unlink()
        self.refresh_probe()
        self.remove(headset=self.hid)
        self.assertFalse(jpeg.exists())
        self.assertFalse(self.cover.exists())
        self.assertFalse(self.art.exists())
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))

    def test_steam_replacement_after_rejected_repeat_survives_reset(self):
        jpeg = self.reject_repeat_cover()
        jpeg.write_bytes(JPG + b"chosen in Steam")
        self.refresh_probe()
        self.assertEqual(self.reset("grid")["custom_slots"], [])
        self.assertEqual(jpeg.read_bytes(), JPG + b"chosen in Steam")
        self.assertFalse(self.cover.exists())
        self.assertFalse(self.art.exists())

    def test_unchanged_cover_after_rejected_repeat_restores_first_original(self):
        jpeg = self.reject_repeat_cover()
        self.reset("grid")
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.assertFalse(jpeg.exists())
        self.assertFalse(self.art.exists())

    def test_cover_lost_during_failed_write_keeps_original_for_recovery(self):
        self.upload("grid", JPG)
        evaluate = self.evaluate

        def lose_cover(js, timeout=None):
            if "SetCustomArtworkForApp" in js:
                self.cover.with_suffix(".jpg").unlink()
                raise SystemExit("Interrupted")
            return evaluate(js, timeout)

        with patch.object(self, "evaluate", side_effect=lose_cover), self.assertRaisesRegex(server.Failure, "Interrupted"):
            self.upload("grid", JPG + b"second")
        with self.assertRaisesRegex(server.Failure, "didn't finish saving"):
            self.remove(headset=self.hid)
        original = json.loads((self.art / "grid.original").read_bytes())
        self.assertEqual(base64.b64decode(original["png"]), PNG)
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))

    def test_linked_artwork_storage_blocks_removal_until_restored(self):
        self.upload("grid", JPG)
        storage = self.art.parent
        moved = storage.rename(self.hs["home"] / "moved-artwork")
        saved = snapshot_tree(moved)
        storage.symlink_to(moved, target_is_directory=True)
        self.refresh_probe()
        request = {"action": "remove", "id": self.id, "headset": self.hid, "import_ref": self.ref}
        with self.assertRaisesRegex(server.Failure, "artwork"):
            server.imported_action(request)
        self.assertEqual(snapshot_tree(moved), saved)
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        self.assertEqual(self.cover.with_suffix(".jpg").read_bytes(), JPG)
        storage.unlink()
        moved.rename(storage)
        self.refresh_probe()
        server.imported_action(request)
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.assertFalse(self.art.exists())

    def test_first_icon_rejection_allows_retrying_only_the_pending_image(self):
        self.save_icon(self.old_icon)
        with self.vdf_icon_client(reject_attempt=1) as attempts:
            with self.assertRaisesRegex(server.Failure, "Steam unavailable"):
                self.upload("icon")
            self.refresh_probe()
            saved = snapshot_tree(self.art)
            with self.assertRaisesRegex(server.Failure, "icon"):
                self.upload("icon", PNG + b"different")
            with self.assertRaisesRegex(server.Failure, "icon"):
                self.remove(headset=self.hid)
            self.assertEqual(snapshot_tree(self.art), saved)
            self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
            self.assertEqual(len(attempts), 1)
            self.upload("icon")
            self.assertEqual(Path(self.icon).read_bytes(), PNG)
            self.reset("icon")
            self.assertEqual(self.icon, self.old_icon)
            self.refresh_probe()
            server.imported_action({"action": "remove", "id": self.id, "headset": self.hid, "import_ref": self.ref})
        self.assertEqual(len(attempts), 3)
        self.assertFalse(self.art.exists())
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))

    def edit_in_steam_after_rejected_empty_cover(self):
        self.cover.unlink()
        evaluate = self.evaluate

        def reject(js, timeout=None):
            if "SetCustomArtworkForApp" in js:
                raise SystemExit("Steam unavailable")
            return evaluate(js, timeout)

        with patch.object(self, "evaluate", side_effect=reject), self.assertRaisesRegex(server.Failure, "Steam unavailable"):
            self.upload("grid", JPG)
        newer = JPG[:2] + b"\xff\xfe\x00\x07Steam" + JPG[2:]
        jpeg = self.cover.with_suffix(".jpg")
        jpeg.write_bytes(newer)
        self.refresh_probe()
        return jpeg, newer

    def test_steam_edit_after_rejected_first_upload_survives_reset(self):
        jpeg, newer = self.edit_in_steam_after_rejected_empty_cover()
        self.assertEqual(self.reset("grid")["custom_slots"], [])
        self.assertEqual(jpeg.read_bytes(), newer)
        self.assertFalse(self.art.exists())

    def test_steam_edit_after_rejected_first_upload_survives_removal(self):
        jpeg, newer = self.edit_in_steam_after_rejected_empty_cover()
        server.imported_action({"action": "remove", "id": self.id, "headset": self.hid, "import_ref": self.ref})
        self.assertEqual(jpeg.read_bytes(), newer)
        self.assertFalse(self.art.exists())
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))

    def lose_setter_reply(self, operation, error):
        evaluate = self.evaluate

        def lose_reply(js, timeout=None):
            result = evaluate(js, timeout)
            if "SetCustomArtworkForApp" in js:
                raise error
            return result

        with patch.object(self, "evaluate", side_effect=lose_reply), self.assertRaises(server.Failure):
            operation()
        self.refresh_probe()
        self.assertEqual(server.custom_artwork_status(self.query)["custom_slots"], ["grid"])

    def test_complete_upload_lost_reply_then_steam_edit(self):
        self.cover.unlink()
        jpeg = self.cover.with_suffix(".jpg")
        self.lose_setter_reply(lambda: self.upload("grid", JPG), TimeoutError())
        self.assertEqual(jpeg.read_bytes(), JPG)
        newer = JPG[:2] + b"\xff\xfe\x00\x07Steam" + JPG[2:]
        jpeg.write_bytes(newer)
        self.refresh_probe()
        self.assertEqual(self.reset("grid")["custom_slots"], [])
        self.refresh_probe()
        server.imported_action({"action": "remove", "id": self.id, "headset": self.hid, "import_ref": self.ref})
        self.assertEqual(jpeg.read_bytes(), newer)
        self.assertFalse(self.art.exists())

    def test_complete_upload_lost_reply_then_steam_clear(self):
        jpeg = self.cover.with_suffix(".jpg")
        self.cover.rename(jpeg)
        jpeg.write_bytes(JPG + b"original")
        self.lose_setter_reply(lambda: self.upload("grid", JPG), TimeoutError())
        self.assertEqual(jpeg.read_bytes(), JPG)
        jpeg.unlink()
        self.refresh_probe()
        server.imported_action({"action": "remove", "id": self.id, "headset": self.hid, "import_ref": self.ref})
        self.assertFalse(jpeg.exists())
        self.assertFalse(self.art.exists())

    def test_complete_restore_lost_reply_then_steam_edit(self):
        self.upload("grid", JPG)
        self.lose_setter_reply(lambda: self.reset("grid"), EOFError())
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.cover.write_bytes(PNG + b"newer")
        self.refresh_probe()
        server.imported_action({"action": "remove", "id": self.id, "headset": self.hid, "import_ref": self.ref})
        self.assertEqual(self.cover.read_bytes(), PNG + b"newer")
        self.assertFalse(self.cover.with_suffix(".jpg").exists())
        self.assertFalse(self.art.exists())

    def test_complete_upload_lost_reply_then_steam_adds_another_format(self):
        self.lose_setter_reply(lambda: self.upload("grid", PNG + b"custom"), TimeoutError())
        jpeg = self.cover.with_suffix(".jpg")
        jpeg.write_bytes(JPG)
        self.refresh_probe()
        self.reset("grid")
        self.assertEqual(jpeg.read_bytes(), JPG)
        self.assertFalse(self.cover.exists())
        self.assertFalse(self.art.exists())

    def test_old_picker_and_details_cannot_act_on_a_reused_import_id(self):
        from test_frame_existing import make_test_apk
        self.upload('grid', JPG)
        self.refresh_probe()
        first = server.custom_artwork_status(self.query)
        old_query = self.query
        target = {'id': self.id, 'headset': self.hid, 'import_ref': first['import_ref']}
        other = self.hs['ext_and_dir'].parent / 'OtherPlayer'
        other.mkdir()
        script = other / 'run-lepton.sh'
        script.write_bytes((self.hs['ext_and_dir'] / script.name).read_bytes())
        script.chmod(0o755)
        (other / 'player.apk').write_bytes(make_test_apk('org.external.otherplayer'))
        self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([{
            'appid': APP, 'name': 'Other Player', 'exe': f'"{script}"', 'start_dir': f'"{other}"',
        }]))
        self.refresh_probe()
        self.remove(headset=self.hid, forget_only=True)
        saved = snapshot_tree(self.art)
        self.refresh_probe()
        report = frame_existing.scan()
        result = frame_existing.import_selected(report['scan_token'], [self.id])
        current = result['items'][0]
        self.assertEqual((current['name'], current['status']), ('Other Player', 'ready'))
        self.assertTrue(current['artwork_variant'])
        self.refresh_probe()
        self.select_reference(current)
        self.upload('hero', JPG)
        self.refresh_probe()
        stale = [
            lambda: server.custom_artwork_status(old_query),
            lambda: server.custom_artwork_image(old_query + '&slot=hero'),
            lambda: server.custom_artwork_post(dict(target, kind='imported', action='reset', all=True)),
            lambda: server.custom_artwork_post(dict(target, kind='imported', action='upload', slot='logo',
                                                    data=base64.b64encode(PNG).decode())),
            lambda: server.imported_action(dict(target, action='remove')),
            lambda: server.imported_action(dict(target, action='remove', forget_only=True)),
            lambda: server.imported_action(dict(target, action='launch')),
        ]
        frame_android.ssh.reset_mock()
        for index, operation in enumerate(stale):
            with self.subTest(index=index):
                with self.assertRaisesRegex(server.Failure, 'imported app changed') as failure:
                    operation()
                self.assertEqual(failure.exception.status, 409)
        frame_android.ssh.assert_not_called()
        self.assertNotEqual(first['import_ref'], self.ref)
        self.assertEqual(snapshot_tree(self.art), saved)
        self.assertEqual(server.custom_artwork_status(self.query)['custom_slots'], ['hero'])
        self.assertEqual(server.custom_artwork_image(self.query + '&slot=hero'), (JPG, 'image/jpeg'))
        self.reset('hero')
        server.imported_action(dict(target, action='remove', import_ref=self.ref))
        self.assertFalse(frame_existing.saved_items_for(headset_id=self.hid))

    def queue_upload(self, slot, raw, raise_timeout=True):
        evaluate, queued = self.evaluate, []

        def delay(js, timeout=None):
            if 'SetCustomArtworkForApp' in js or 'SetShortcutIcon' in js:
                queued.append(js)
                if raise_timeout:
                    raise TimeoutError()
                return
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=delay), self.assertRaises(server.Failure):
            self.upload(slot, raw)
        self.refresh_probe()
        status = server.custom_artwork_status(self.query)
        self.assertEqual(status['custom_slots'], [slot])
        keep = self.keep_request(slot, status)
        saved = snapshot_tree(self.art)
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        with self.assertRaises(server.Failure):
            self.reset(slot)
        # Retrying the same request while it is still queued must not let
        # cleanup race the first request, even if the retry would succeed.
        with self.assertRaises(server.Failure):
            self.upload(slot, raw)
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        self.assertEqual(snapshot_tree(self.art), saved)
        evaluate(queued[0])
        return keep

    def test_pending_cover_protects_personal_jpeg_until_setter_lands(self):
        self.cover.unlink()
        jpeg = self.cover.with_suffix('.jpg')
        personal = JPG[:2] + b'\xff\xfe\x00\x07Steam' + JPG[2:]
        jpeg.write_bytes(personal)
        keep = self.queue_upload('grid', JPG)
        self.assertEqual(jpeg.read_bytes(), JPG)
        with self.assertRaises(server.Failure):
            server.custom_artwork_post(keep)
        self.remove(headset=self.hid)
        self.assertEqual(jpeg.read_bytes(), personal)
        self.assertFalse(self.art.exists())

    def test_pending_live_icon_keeps_file_until_setter_lands(self):
        self.queue_upload('icon', PNG)
        self.assertEqual(Path(self.icon).read_bytes(), PNG)
        self.remove(headset=self.hid)
        self.assertEqual(self.icon, self.old_icon)
        self.assertFalse(self.art.exists())

    def test_interrupted_icon_then_steam_edit_keeps_both_paths(self):
        evaluate = self.evaluate

        def stop(js, timeout=None):
            result = evaluate(js, timeout)
            if 'SetShortcutIcon' in js:
                raise KeyboardInterrupt
            return result

        with patch.object(self, 'evaluate', side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.upload('icon')
        managed = Path(self.icon)
        self.icon = 'newer Steam icon'
        self.refresh_probe()
        status = server.custom_artwork_status(self.query)
        self.assertEqual([s['slot'] for s in status['slots'] if s.get('can_keep')], ['icon'])
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        server.custom_artwork_post(self.keep_request('icon', status))
        self.remove(headset=self.hid)
        self.assertEqual(self.icon, 'newer Steam icon')
        self.assertEqual(managed.read_bytes(), PNG)
        self.assertEqual([json.loads(p.read_bytes()) for p in self.art.rglob('icon.original')], [self.old_icon])

    def test_pending_clear_cannot_run_twice_and_erase_a_later_choice(self):
        self.upload('logo')
        evaluate, queued = self.evaluate, []

        def delay(js, timeout=None):
            if 'ClearCustomArtworkForApp' in js:
                queued.append(js)
                raise TimeoutError()
            return evaluate(js, timeout)

        with patch.object(self, 'evaluate', side_effect=delay), self.assertRaises(server.Failure):
            self.reset('logo')
        with self.assertRaises(server.Failure):
            self.remove(headset=self.hid)
        evaluate(queued[0])
        self.remove(headset=self.hid)
        self.assertFalse(self.art.exists())
        self.assertFalse((self.grid / f'{APP}_logo.png').exists())

    def test_pending_empty_logo_is_cleared_after_setter_lands(self):
        self.queue_upload('logo', PNG, False)
        logo = self.grid / f'{APP}_logo.png'
        self.assertEqual(logo.read_bytes(), PNG)
        self.remove(headset=self.hid)
        self.assertFalse(logo.exists())

    @unittest.skipIf(getattr(os, 'geteuid', lambda: 0)() == 0, 'Needs permissions enforced')
    def test_inaccessible_backup_blocks_removal_until_permissions_return(self):
        self.upload('grid', JPG)
        saved = snapshot_tree(self.art)
        parent = self.art.parent
        mode = parent.stat().st_mode
        try:
            parent.chmod(0o400)
            self.refresh_probe()
            self.assertIn(self.id, self.probe['artwork_ids'])
            with self.assertRaises(server.Failure):
                self.remove(headset=self.hid)
        finally:
            parent.chmod(mode)
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        self.assertEqual(snapshot_tree(self.art), saved)
        self.refresh_probe()
        self.remove(headset=self.hid)
        self.assertEqual(self.cover.read_bytes(), PNG)

    def delayed_logo(self, raise_timeout):
        self.queue_upload('logo', PNG, raise_timeout)
        logo = self.grid / f'{APP}_logo.png'
        self.assertEqual(logo.read_bytes(), PNG)
        return logo

    def test_late_write_after_timeout_then_new_format_survives_reset(self):
        logo = self.delayed_logo(True)
        self.assertEqual(server.custom_artwork_image(self.query + '&slot=logo'), (PNG, 'image/png'))
        logo.with_suffix('.jpg').write_bytes(JPG)
        self.reset('logo')
        self.assertFalse(logo.exists())
        self.assertEqual(server.custom_artwork_image(self.query + '&slot=logo'), (JPG, 'image/jpeg'))

    def test_late_write_with_new_format_survives_removal_without_preview(self):
        logo = self.delayed_logo(False)
        logo.with_suffix('.jpg').write_bytes(JPG)
        self.remove(headset=self.hid)
        self.assertFalse(logo.exists())
        self.assertEqual(logo.with_suffix('.jpg').read_bytes(), JPG)

    def interrupted_grid_upload(self):
        self.cover.unlink()
        self.cover.with_suffix('.jpg').write_bytes(JPG + b'original')
        evaluate = self.evaluate

        def stop(js, timeout=None):
            result = evaluate(js, timeout)
            if 'SetCustomArtworkForApp' in js:
                raise KeyboardInterrupt  # Escape the setter's error handling before it checkpoints.
            return result

        with patch.object(self, 'evaluate', side_effect=stop), self.assertRaises(KeyboardInterrupt):
            self.upload('grid', JPG)
        self.refresh_probe()
        return self.cover.with_suffix('.jpg')

    def test_keep_current_after_interrupted_upload_and_steam_edit(self):
        jpeg = self.interrupted_grid_upload()
        original = (self.art / 'grid.original').read_bytes()
        newer = JPG[:2] + b'\xff\xfe\x00\x07Steam' + JPG[2:]
        jpeg.write_bytes(newer)
        self.assertEqual(server.custom_artwork_image(self.query + '&slot=grid'), (newer, 'image/jpeg'))
        status = server.custom_artwork_status(self.query)
        self.assertEqual([s['slot'] for s in status['slots'] if s.get('can_keep')], ['grid'])
        with self.assertRaises(server.Failure):
            self.reset('grid')
        keep = self.keep_request('grid', status)
        for wrong in (dict(headset='b' * 16), dict(import_ref='0' * 32), dict(slot='all'), dict(slot='icon')):
            with self.assertRaises(server.Failure):
                server.custom_artwork_post({**keep, **wrong})
        self.assertEqual(server.custom_artwork_post(keep)['custom_slots'], [])
        self.assertEqual(jpeg.read_bytes(), newer)
        self.upload('grid', JPG)
        with self.assertRaises(server.Failure):
            server.custom_artwork_post(keep)
        self.remove(headset=self.hid)
        self.assertEqual(jpeg.read_bytes(), newer)
        self.assertEqual([p.read_bytes() for p in self.art.rglob('grid.original')], [original])

    def test_status_recovers_interrupted_complete_write_before_steam_edit(self):
        jpeg = self.interrupted_grid_upload()
        self.assertEqual(server.custom_artwork_status(self.query)['custom_slots'], ['grid'])
        newer = JPG[:2] + b'\xff\xfe\x00\x07Steam' + JPG[2:]
        jpeg.write_bytes(newer)
        self.reset('grid')
        self.assertEqual(jpeg.read_bytes(), newer)
        self.assertFalse(self.art.exists())

    def test_preview_recovers_interrupted_complete_write_before_steam_clear(self):
        jpeg = self.interrupted_grid_upload()
        self.assertEqual(server.custom_artwork_image(self.query + '&slot=grid'), (JPG, 'image/jpeg'))
        jpeg.unlink()
        self.remove(headset=self.hid)
        self.assertFalse(jpeg.exists())
        self.assertFalse(self.art.exists())

    def test_reimport_without_artwork_also_invalidates_old_details(self):
        old = {"id": self.id, "headset": self.hid, "import_ref": self.ref, "action": "remove"}
        server.imported_action(old)
        report = frame_existing.scan()
        fresh = frame_existing.import_selected(report["scan_token"], [self.id])["items"][0]
        self.assertNotEqual(self.ref, fresh["import_ref"])
        with self.assertRaisesRegex(server.Failure, "imported app changed"):
            server.imported_action(old)
        with self.assertRaisesRegex(server.Failure, "imported app changed"):
            server.custom_artwork_upload("imported", self.id, "grid", JPG, self.hid, self.ref)
        self.select_reference(fresh)
        self.upload("grid", JPG)
        self.reset()
        self.assertEqual(self.cover.read_bytes(), PNG)
