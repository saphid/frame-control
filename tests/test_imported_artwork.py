"""Run the imported artwork API and Frame-side script on a synthetic Frame."""
import sandbox  # noqa: F401
import base64
import contextlib
import io
import json
import os
from pathlib import Path
import re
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
        frame_existing.import_selected(report["scan_token"], [self.id])
        self.query = f"kind=imported&id={self.id}&headset={self.hid}"
        self.art = self.hs["home"] / ".local/share/frame-control/imported-artwork" / self.id

    def ssh(self, cmd, input, timeout):
        self.assertEqual(cmd, "python3 -")
        script = input.replace('"/etc/machine-id"', repr(str(self.hs["etc"] / "machine-id")))
        script = script.replace("print(json.dumps(imported_artwork(", "steam.evaluate = evaluate\nprint(json.dumps(imported_artwork(")
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                exec(script, {"evaluate": self.evaluate})
        except SystemExit as error:
            raise frame_android.FrameError(str(error)) from None
        return output.getvalue()

    def evaluate(self, js, timeout=None):
        # Stand in for Chromium's canvas and Steam's artwork APIs. Steam
        # leaves the other extension in place and stores the icon by path.
        if "renderLibraryArtwork(" in js:
            source = json.loads(js.rsplit("renderLibraryArtwork(", 1)[1][:-1])
            return {"images": source["images"]}
        self.assertIn(f"const id = {APP};", js)
        self.assertIn("String(111111)", js)
        if js.endswith("})()") and "SteamClient.Apps." not in js and "strShortcutIcon" not in js:
            return
        if "strShortcutIcon" in js:
            return self.icon
        if "SetShortcutIcon" in js:
            self.icon = json.JSONDecoder().raw_decode(js.split("SetShortcutIcon(id, ")[1])[0]
            return
        suffix = ("p", "_hero", "_logo", "")
        if "SetCustomArtworkForApp" in js:
            raw, ext, kind = json.loads("[" + js.split("SetCustomArtworkForApp(id, ")[1].split(");")[0] + "]")
            (self.grid / f"{APP}{suffix[kind]}.{ext}").write_bytes(base64.b64decode(raw))
        else:
            kind = int(re.search(r"ClearCustomArtworkForApp\(id, (\d)\)", js)[1])
            for path in self.grid.glob(f"{APP}{suffix[kind]}.*"):
                path.unlink()

    def upload(self, slot, raw=PNG):
        return server.custom_artwork_upload("imported", self.id, slot, raw, self.hid)

    def reset(self, slot="all"):
        return server.custom_artwork_post({"kind": "imported", "id": self.id, "headset": self.hid,
                                           "action": "reset", "slot": slot})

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
        self.probe = run_probe_against_headset(self.hs, active_account="111111", steam_running=True)
        frame_existing.probe_frame.return_value = self.probe
        frame_existing.remove_reference(self.id)
        self.assertEqual(self.cover.read_bytes(), PNG + b"newer")
        self.assertEqual(list(self.grid.iterdir()), [self.cover])
        self.assertEqual(self.icon, "new icon in Steam")
        self.assertFalse(self.art.exists())
        self.assertEqual(frame_existing.saved_items_for(headset_id=self.hid), [])
        self.assertEqual(snapshot_tree(self.hs["ext_and_dir"]), self.before)

    def test_wrong_target_and_linked_paths_do_not_write(self):
        with self.assertRaises(server.Failure):
            server.custom_artwork_upload("imported", self.id, "grid", PNG, "a" * 16)
        with self.assertRaises(server.Failure):
            server.custom_artwork_upload("imported", self.id, "grid", PNG)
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
                frame_existing.remove_reference(self.id)
        self.assertTrue(self.art.exists())
        self.assertTrue(frame_existing.saved_items_for(headset_id=self.hid))
        frame_existing.remove_reference(self.id)
        self.assertEqual(self.cover.read_bytes(), PNG)
        self.assertFalse(self.art.exists())

    def test_icon_path_from_shortcuts_vdf_round_trips_verbatim(self):
        original = '"' + self.old_icon + '"'
        def save_icon(path):
            shortcut = build_shortcuts_vdf([{"appid": APP, "name": "Importer"}])
            self.hs["acct1_vdf"].write_bytes(shortcut[:-3] + _vdf_str("icon", path) + shortcut[-3:])

        save_icon(original)
        evaluate = self.evaluate

        def use_vdf(js, timeout=None):
            if "strShortcutIcon" in js:
                return None
            result = evaluate(js, timeout)
            if "SetShortcutIcon" in js:
                save_icon(self.icon)
            return result

        with patch.object(self, "evaluate", side_effect=use_vdf):
            self.assertEqual(server.custom_artwork_image(self.query + "&slot=icon"), (PNG, "image/png"))
            self.upload("icon")
            self.upload("icon", PNG + b"second")
            self.reset("icon")
        self.assertEqual(self.icon, original)
        self.assertFalse(self.art.exists())
