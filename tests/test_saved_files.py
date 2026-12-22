"""What the app keeps for the user in files of its own. One that's damaged or can't be read is neither empty nor a yes.

Run: python3 -m unittest discover -s tests -p "test_saved_files.py"
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import errno
import io
import itertools
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_devices as fd  # noqa: E402
import frame_host  # noqa: E402
import frame_report  # noqa: E402
import frame_telemetry as tm  # noqa: E402

DAMAGE = (b"{", b"\xff\xfe\x00", b"[]", b"", b"null", b"[" * 100_000)


class SavedFiles(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        for patch in (mock.patch.multiple(tm, STATE=self.dir, SETTINGS=self.dir / "settings.json", OUTBOX=self.dir / "outbox.jsonl", SENT=self.dir / "sent.jsonl"),
                      mock.patch.dict(os.environ, {"FRAME_CONTROL_DATA_DIR": folder.name, "FRAME_CONTROL_POSTHOG_KEY": "phc_test", "FRAME_CONTROL_PACKAGED": "1",
                                                   "FRAME_CONTROL_POSTHOG_HOST": "http://127.0.0.1:9", "FRAME_CONTROL_TELEMETRY": "1", "DO_NOT_TRACK": ""})):
            patch.start()
            self.addCleanup(patch.stop)
        self.post = mock.patch.object(tm, "post").start()
        self.addCleanup(mock.patch.stopall)

    def problems(self, path):
        """Each way in which the file can't be used -> (whether it's still there and only can't be read, what it holds)."""
        good = path.read_bytes()
        for damage in DAMAGE:
            with self.subTest(damage[:9]):
                path.write_bytes(damage)
                yield False, damage
                for kept in self.kept(path):
                    kept.unlink()
        if os.name != "nt" and os.geteuid():
            with self.subTest("can't be read"):
                path.write_bytes(good)
                path.chmod(0)
                try:
                    yield True, good
                finally:
                    path.chmod(0o600)
        path.write_bytes(good)

    @staticmethod
    def kept(path):
        return [p for p in path.parent.iterdir() if p.name.startswith(f"{path.name}.damaged-")]

    def stays(self, path, locked, data):
        """Nothing has been written over it."""
        if locked:
            path.chmod(0o600)
        self.assertEqual((path.read_bytes(), self.kept(path)), (data, []))
        if locked:
            path.chmod(0)

    def changes(self, path, locked, data, change):
        """What the user chooses now: it takes a damaged file's place, which is kept. One that can't be read says so."""
        if locked:
            with self.assertRaises(RuntimeError) as raised:
                change()
            self.assertIn("can't be read", str(raised.exception))
            self.stays(path, locked, data)
        else:
            change()
            self.assertEqual([p.read_bytes() for p in self.kept(path)], [data])

    def test_a_copy_of_every_damaged_one_is_kept(self):
        """Also of two in the same second, once each, and before anything is written."""
        path = self.dir / "x.json"
        with mock.patch.object(frame_host.time, "strftime", return_value="20261222-150000"):
            for damage in (b"{", b"[", b"[", b"{"):
                path.write_bytes(damage)
                frame_host.before_saving(path, frame_host.load_saved(path)[1])
                self.assertEqual(path.read_bytes(), damage)
        self.assertEqual(sorted(p.read_bytes() for p in self.kept(path)), [b"[", b"{"])
        path.write_bytes(b"(")
        with mock.patch.object(frame_host.shutil, "copymode", side_effect=OSError(errno.ENOSPC, "No space left on device")), self.assertRaises(frame_host.CantReplace) as raised:
            frame_host.before_saving(path, frame_host.DAMAGED)
        self.assertEqual(len(self.kept(path)), 2)  # no half copy
        with mock.patch.object(frame_host.os, "open", side_effect=FileExistsError), mock.patch.object(Path, "read_bytes", side_effect=lambda: next(others)), \
                self.assertRaises(frame_host.CantReplace):
            others = (str(n).encode() for n in range(2000))
            frame_host.before_saving(path, frame_host.DAMAGED)
        self.assertIn("couldn't be copied, so nothing was changed in it (No space left on device)", str(raised.exception))

    @unittest.skipIf(os.name == "nt", "needs a symlink")
    def test_a_link_to_a_file_that_isnt_there_isnt_missing(self):
        tm.SETTINGS.symlink_to(self.dir / "not mounted" / "settings.json")
        self.assertEqual([tm.enabled(level) for level in tm.LEVELS], [False] * 3)
        with self.assertRaisesRegex(frame_host.CantReplace, "it's a link to a file that isn't there"):
            tm.update_settings({"usage": True})
        self.assertTrue(tm.SETTINGS.is_symlink())

    def test_a_save_that_fails_doesnt_turn_anything_on(self):
        """The damaged file is still there afterwards, so nothing counts as a first run."""
        tm.SETTINGS.write_bytes(b"{")
        with mock.patch.object(os, "replace", side_effect=OSError(errno.ENOSPC, "No space left on device")), self.assertRaises(frame_host.CantReplace):
            tm.update_settings({"diagnostics": True})  # whoever asked for it hears about it
        self.assertEqual(tm.SETTINGS.read_bytes(), b"{")
        self.assertEqual([tm.enabled(level) for level in tm.LEVELS], [False] * 3)

    def queue(self):
        tm.update_settings({"usage": True, "compat": True, "diagnostics": True, "noticeShown": True})
        for level in tm.LEVELS:
            self.assertTrue(tm.capture("x", {}, level=level))

    def test_an_outbox_that_cant_be_read_isnt_empty(self):
        """Whichever read it is: an event whose level is off is never sent, and none that's waiting is lost."""
        self.queue()
        waiting, real = tm.OUTBOX.read_bytes(), open
        tm.SETTINGS.write_text(json.dumps({**tm.settings(), "usage": False}), encoding="utf-8")  # by another copy of the app
        for fails in range(1, 3):
            tm.OUTBOX.write_bytes(waiting)
            reads = []

            def fail(path, *args, fails=fails, reads=reads, **kwargs):
                if path == tm.OUTBOX:
                    reads.append(path)
                    if len(reads) == fails:
                        raise PermissionError(13, "in use")
                return real(path, *args, **kwargs)
            self.post.reset_mock()
            with self.subTest(fails=fails), mock.patch.object(tm, "open", fail, create=True):
                try:
                    tm.flush()
                except OSError:
                    pass  # it's sent again, with the same ids
                sent = [e["properties"]["level"] for call in self.post.call_args_list for e in call.args[0]]
                self.assertEqual(sent, [] if fails == 1 else ["compat", "diagnostics"])
                self.assertEqual(len(reads), fails)  # that read did fail, and there's none after it
                if fails == 1:
                    self.assertEqual(tm.OUTBOX.read_bytes(), waiting)
        tm.OUTBOX.write_bytes(waiting)
        def fail_once(path, *args, reads=None, **kwargs):
            if path == tm.OUTBOX and not failed:
                failed.append(path)
                raise PermissionError(13, "in use")
            return real(path, *args, **kwargs)
        failed = []
        with mock.patch.object(tm, "open", fail_once, create=True):
            self.assertFalse(tm.capture("x", {}, level="compat"))
        self.assertEqual((len(failed), tm.OUTBOX.read_bytes()), (1, waiting))
        # More than one batch: what's behind it stays too if the read after sending fails.
        rows = [{**tm._read_lines(tm.OUTBOX)[1], "uuid": str(n)} for n in range(130)]
        tm._write_lines(tm.OUTBOX, rows)
        self.post.side_effect = lambda *_: failed.clear()
        with mock.patch.object(tm, "open", fail_once, create=True), self.assertRaises(OSError):
            failed.append("not before sending")
            tm.flush()
        self.assertEqual(len(tm._read_lines(tm.OUTBOX)), 130)

    def test_another_copy_of_the_app_doesnt_undo_a_choice(self):
        """It saves something of its own at the same moment. Two real processes."""
        self.queue()
        script = ("import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; import frame_telemetry as t; d = Path(sys.argv[2])\n"
                  "t.STATE, t.SETTINGS, t.OUTBOX, t.SENT = d, d / 'settings.json', d / 'outbox.jsonl', d / 'sent.jsonl'\n"
                  "real = t._save\n"
                  "def save(s, **k):\n    print('ready', flush=True); sys.stdin.readline(); real(s, **k)\n"
                  "t._save = save; t.frame_seen('20260101', '3.7'); print('done', flush=True)")
        other = subprocess.Popen([sys.executable, "-c", script, str(ROOT / "ui"), str(self.dir)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                 env={**os.environ, "DO_NOT_TRACK": "1"})
        try:
            self.assertEqual(other.stdout.readline(), "ready\n")  # it has read the settings
            waits, real = threading.Event(), fd.file_lock

            @contextlib.contextmanager
            def file_lock(*args, **kwargs):
                try:
                    lock = real(*args, **kwargs)
                    lock.__enter__()
                except OSError:
                    waits.set()
                    raise
                try:
                    yield
                finally:
                    lock.__exit__(None, None, None)
            with mock.patch.object(fd, "file_lock", file_lock), mock.patch.object(tm, "SHORT_WAIT", 60):
                off = threading.Thread(target=tm.update_settings, args=({"usage": False},))
                off.start()
                self.assertTrue(waits.wait(30), "the choice didn't wait for the other one")
                self.assertTrue(tm._lock.acquire(timeout=20), "it holds up everything else in this process")
                tm._lock.release()
                other.stdin.write("\n")
                other.stdin.flush()
                self.assertEqual(other.stdout.readline(), "done\n")
                off.join(60)
            self.assertFalse(off.is_alive())
        finally:
            other.stdin.close()
            other.stdout.close()
            other.wait(10)
        self.assertEqual((tm.settings()["usage"], tm.settings()["frames_seen"]), (False, ["20260101/3.7"]))
        self.assertNotIn("usage", [e["properties"]["level"] for e in tm._read_lines(tm.OUTBOX)])

    def test_only_a_choice_waits_for_the_lock(self):
        """The one that another copy of the app holds. Nothing goes on without it, and what the app does by itself is
        left out at once: the server's start would wait too."""
        self.queue()
        holder = subprocess.Popen([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; import frame_devices as d\n"
                                   "with d.file_lock(Path(sys.argv[2])):\n    print('held', flush=True); sys.stdin.readline()", str(ROOT / "ui"), str(self.dir / "telemetry.lock")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline(), "held\n")
            before = tm.SETTINGS.read_bytes(), tm.OUTBOX.read_bytes()
            with mock.patch.object(tm.time, "monotonic", side_effect=itertools.count(0, 0.1).__next__), mock.patch.object(tm.time, "sleep") as sleep:
                self.assertFalse(tm.capture("x"))
                self.assertEqual(tm.flush(), 0)
                tm.frame_seen("20260101", "3.7")
                with self.assertRaises(OSError):
                    tm.app_started()
                with self.assertRaises(frame_host.CantReplace):
                    tm.update_settings({"noticeShown": True})  # the page does that by itself
                with mock.patch.object(tm, "_flusher", None), mock.patch.object(tm.threading, "Thread") as thread, mock.patch.object(tm, "_health_tick"):
                    tm.start()
                thread.return_value.start.assert_called_once()
                sleep.assert_not_called()
                with self.assertRaisesRegex(frame_host.CantReplace, "another copy of Frame Control is using it"):
                    tm.update_settings({"usage": False})
                sleep.assert_called()
                self.assertEqual((tm.SETTINGS.read_bytes(), tm.OUTBOX.read_bytes()), before)
                tm.SETTINGS.unlink()  # a first run, just as the other one saves a choice
                self.assertEqual((tm.enabled("usage"), tm.SETTINGS.exists()), (False, False))
        finally:
            holder.stdin.close()
            holder.stdout.close()
            holder.wait(10)
        self.assertTrue(tm.enabled("usage"))
        self.assertTrue(tm.SETTINGS.exists())
        with mock.patch.object(fd, "file_lock", side_effect=AssertionError("not for a build it knows")):
            tm.SETTINGS.write_text(json.dumps({**tm.settings(), "frames_seen": ["20260101/3.7"]}), encoding="utf-8")
            tm.frame_seen("20260101", "3.7")

    def test_reports_say_that_the_choices_cant_be_read(self):
        self.assertIn("Analytics: usage on", frame_report.diagnostics())
        tm.SETTINGS.write_bytes(b"{")
        self.assertIn("Analytics: choices can't be read (it's damaged), so all off", frame_report.diagnostics())

    def test_one_read_that_fails_loses_nothing(self):
        """What's waiting stays if the choices can't be read before sending. Afterwards, they're read once more."""
        tm.update_settings({"compat": True, "diagnostics": True, "noticeShown": True})
        for level in tm.LEVELS:
            self.assertTrue(tm.capture("compat_report" if level == "compat" else "x", {"id": "r-1"}, level=level))
        waiting, real = tm.OUTBOX.read_bytes(), frame_host.load_saved
        for fails in range(1, 3):
            tm.OUTBOX.write_bytes(waiting)
            reads = []

            def load_saved(path, *args, fails=fails, reads=reads):
                reads.append(path)
                return (None, "Permission denied") if len(reads) == fails else real(path, *args)
            with self.subTest(fails=fails), mock.patch.object(frame_host, "load_saved", side_effect=load_saved):
                sent = tm.flush()
                self.assertEqual((sent, len(tm._read_lines(tm.OUTBOX))), (0, 3) if fails == 1 else (3, 0))
                self.assertEqual(len(reads), fails)  # that read did fail, and there's none after it
        with mock.patch.object(frame_host, "WINDOWS", True), mock.patch.object(frame_host.time, "sleep") as sleep, \
                mock.patch.object(Path, "read_bytes", side_effect=[PermissionError(13, "in use"), b"{}"]):
            self.assertEqual(frame_host.load_saved(tm.SETTINGS), ({}, None))
        sleep.assert_called_once()

    def test_what_was_sent_isnt_remembered_over_a_file_with_a_problem(self):
        tm.update_settings({"compat": True, "noticeShown": True})
        tm.capture("compat_report", {"id": "r-1"}, level="compat")
        self.post.side_effect = lambda *_: tm.SETTINGS.write_bytes(b"{")
        self.assertEqual(tm.flush(), 1)
        self.assertEqual(tm.SETTINGS.read_bytes(), b"{")

    def test_an_event_keeps_the_id(self):
        """Its level and id come from one read of the file."""
        tm.update_settings({"usage": True})
        real, reads = frame_host.load_saved, []
        with mock.patch.object(frame_host, "load_saved", side_effect=lambda *a: (reads.append(a), real(*a))[1]):
            self.assertTrue(tm.capture("x"))
        self.assertEqual(len(reads), 1)

    def test_the_page_gets_it_in_plain_words(self):
        import server
        tm.SETTINGS.mkdir()  # there, and not readable as a file
        for path, body, says in (("/api/telemetry", {"usage": True}, f"{tm.SETTINGS} can't be read, so nothing was changed in it ("),
                                 ("/api/telemetry", {"compat": False}, f"{tm.SETTINGS} can't be read")):
            handler, sent = server.Handler.__new__(server.Handler), []
            raw = json.dumps(body).encode()
            handler.path, handler.rfile, handler.headers = path, io.BytesIO(raw), {"Content-Length": str(len(raw))}
            handler.local_request = lambda: True
            handler.send_json = lambda obj, status=200, sent=sent: sent.append((status, obj["error"]))
            handler.do_POST()
            self.assertEqual(sent[0][0], 409)
            self.assertTrue(sent[0][1].startswith(says), sent)

    def test_missing_isnt_a_problem(self):
        path = self.dir / "x.json"
        self.assertEqual(frame_host.load_saved(path), (None, None))
        frame_host.before_saving(path, None)
        self.assertTrue(tm.settings()["usage"])
        self.assertIsNone(tm.state()["problem"])

    def test_usage_choices(self):
        tm.update_settings({"usage": False, "noticeShown": True})
        for locked, data in self.problems(tm.SETTINGS):
            state = tm.state()
            self.assertEqual([state[level] for level in tm.LEVELS], [False] * 3)
            self.assertTrue(state["problem"])
            # What the app does by itself, and the page's notice: nothing is queued, sent or written.
            tm.app_started()
            tm.frame_seen("20260101", "3.7")
            tm.update_settings({"noticeShown": True})
            self.assertFalse(tm.capture("tab_viewed", {"tab": "home"}))
            self.assertEqual(tm.flush(), 0)
            self.stays(tm.SETTINGS, locked, data)
            self.changes(tm.SETTINGS, locked, data, lambda: tm.update_settings({"compat": True}))
            if not locked:
                state = tm.state()
                self.assertEqual(([state[level] for level in tm.LEVELS], state["problem"]), ([False, True, False], None))
        self.post.assert_not_called()
        self.assertFalse(tm.settings()["usage"])  # readable again: what was chosen counts

    def test_a_file_without_a_clear_choice_is_damaged(self):
        """Every version has written all three. Without one, or with something else than on or off, nobody knows."""
        good = {"id": "x", "usage": False, "notice_shown": True, "notice_version": 2, "installed_sent": True, "compat": True, "diagnostics": True}
        renamed = ({**{k: v for k, v in good.items() if k != level}, level[:-1] + level[-1].upper(): good[level]} for level in tm.LEVELS)
        for settings in (*renamed, {"id": "x"}, *({**good, level: value} for level in tm.LEVELS for value in ("yes", 1, None, "false", []))):
            with self.subTest(settings):
                text = json.dumps(settings).encode()
                tm.SETTINGS.write_bytes(text)
                tm.app_started()
                tm.flush()
                self.assertEqual([tm.enabled(level) for level in tm.LEVELS], [False] * 3)
                self.assertEqual((tm.state()["problem"], tm.SETTINGS.read_bytes(), tm._read_lines(tm.OUTBOX)), ("it's damaged", text, []))
        self.post.assert_not_called()
        tm.update_settings(dict.fromkeys(tm.LEVELS, False))  # Keep everything off
        self.assertEqual((tm.state()["problem"], [tm.enabled(level) for level in tm.LEVELS]), (None, [False] * 3))

    def outbox_fails(self, *times):
        """These reads of what's waiting fail."""
        real, reads = open, []

        def fail(path, *args, **kwargs):
            if path == tm.OUTBOX:
                reads.append(path)
                if len(reads) in times:
                    raise PermissionError(13, "in use")
            return real(path, *args, **kwargs)
        return mock.patch.object(tm, "open", fail, create=True)

    def levels_waiting(self):
        return [e["properties"]["level"] for e in tm._read_lines(tm.OUTBOX)]

    def test_what_couldnt_be_deleted_is_never_sent_later(self):
        """Turning a level off says so. Turning it on again deletes that first, or it stays off."""
        for failing in ((1,), (1, 2)):  # also if the page's own look at it fails
            self.queue()
            with self.subTest(failing), self.outbox_fails(*failing):
                state = tm.update_settings({"diagnostics": False})
                self.assertEqual((state["diagnostics"], state["undeleted"]), (False, True))
                self.assertTrue(tm.state()["undeleted"])
            with self.outbox_fails(1):
                self.assertTrue(tm.state()["undeleted"])  # nobody knows
            with self.outbox_fails(1), self.assertRaisesRegex(frame_host.CantReplace, "This stays off, .*outbox.jsonl.*in use"):
                tm.update_settings({"diagnostics": True})
            self.assertEqual((tm.enabled("diagnostics"), self.levels_waiting()), (False, list(tm.LEVELS)))
            with self.outbox_fails(1), self.assertRaises(frame_host.CantReplace):
                tm.update_settings({"diagnostics": True, "usage": False})  # the no counts all the same
            self.assertEqual([tm.settings()[level] for level in tm.LEVELS], [False, True, False])
            state = tm.update_settings({"diagnostics": True})
            self.assertEqual((state["diagnostics"], state["undeleted"], self.levels_waiting()), (True, False, ["compat"]))
            tm.update_settings(dict.fromkeys(tm.LEVELS, False))
        # The next send deletes it too, and a damaged file is only replaced if the level can be turned on.
        self.queue()
        with self.outbox_fails(1):
            tm.update_settings({"diagnostics": False})
        tm.flush()
        self.assertEqual([e["properties"]["level"] for call in self.post.call_args_list for e in call.args[0]], ["usage", "compat"])
        self.assertFalse(tm.state()["undeleted"])
        self.queue()
        tm.SETTINGS.write_bytes(b"{")
        self.assertFalse(tm.state()["undeleted"])  # nobody knows what's off
        with self.outbox_fails(1), self.assertRaises(frame_host.CantReplace):
            tm.update_settings({"usage": True})
        self.assertEqual(tm.SETTINGS.read_bytes(), b"{")
        tm.update_settings({"usage": True})
        self.assertEqual((tm.enabled("usage"), self.levels_waiting()), (True, []))

    def test_what_was_sent_is_noted_even_if_the_lock_is_taken_for_a_moment(self):
        """Otherwise it's sent again, and the page doesn't list it."""
        self.queue()
        real, tries = fd.file_lock, []

        @contextlib.contextmanager
        def file_lock(*args, **kwargs):
            tries.append(args)
            if self.post.called and len(tries) < 4:
                raise OSError("taken")
            with real(*args, **kwargs):
                yield
        with mock.patch.object(fd, "file_lock", file_lock), mock.patch.object(tm.time, "sleep"):
            self.assertEqual(tm.flush(), 3)
        self.assertEqual((len(tries), len(tm.state()["sent"]), self.levels_waiting()), (4, 3, []))

    def test_an_update_report_waits_for_the_next_time_if_the_lock_is_taken(self):
        import frame_update_health as health
        self.queue()
        report = {"from": "0.4.82", "to": "0.4.83", "crash_loop": True, "rolled_back": False, "bad_launches": 2, "started_ok": False}
        with mock.patch.object(health, "STATE", self.dir / "update-health.json"), mock.patch.object(health, "pending", return_value=report):
            with mock.patch.object(fd, "file_lock", return_value=mock.Mock(__enter__=mock.Mock(side_effect=OSError("taken")))), self.assertRaises(OSError):
                health.tick()
            with self.outbox_fails(1), self.assertRaises(OSError):
                health.tick()
            for _ in range(2):
                health.tick()
        self.assertEqual([e["event"] for e in tm._read_lines(tm.OUTBOX)].count("update_health"), 1)

    def test_sharing_what_was_kept_holds_up_nothing(self):
        """However many reports there are: they're looked up without the lock, and written once."""
        import frame_compat_db
        tm.update_settings({"noticeShown": True})
        free, writes, real = [], [], tm._write_lines
        reports = [{"id": f"r-{n}", "package": "a.b"} for n in range(50)]
        with mock.patch.object(frame_compat_db, "shared", side_effect=lambda: free.append(not tm._held)), \
                mock.patch.object(frame_compat_db, "_outbox", side_effect=lambda: (free.append(not tm._held), reports)[1]), \
                mock.patch.object(tm, "_write_lines", side_effect=lambda path, rows: (writes.append(path), real(path, rows))):
            tm.update_settings({"compat": True})
        self.assertEqual((free, writes), ([True, True], [tm.OUTBOX]))
        self.assertEqual([e["properties"]["id"] for e in tm._read_lines(tm.OUTBOX)], [r["id"] for r in reports])
        # Clicked again while the first click still looks them up. And some have been sent before.
        tm._save({**tm.settings(), "compat_sent": ["r-0", "r-1"], "compat": False})
        again = [tm.backfill_compat]
        with mock.patch.object(frame_compat_db, "shared", return_value=False), mock.patch.object(frame_compat_db, "_outbox", side_effect=lambda: (again and again.pop()(), reports)[1]):
            tm.update_settings({"compat": True})
        self.assertEqual([e["properties"]["id"] for e in tm._read_lines(tm.OUTBOX)], [r["id"] for r in reports[2:]])

    def test_after_the_settings_are_deleted_nothing_old_is_sent(self):
        """As the guide says, for a new id. What was turned off may still be waiting then, with the old one."""
        for fails in (False, True):
            self.queue()
            old = tm.settings()["id"]
            with self.outbox_fails(1):
                self.assertTrue(tm.update_settings({"usage": False})["undeleted"])
            tm.SETTINGS.unlink()
            with mock.patch.object(Path, "unlink", side_effect=PermissionError(13, "in use")) if fails else contextlib.nullcontext():
                tm.app_started()
            state = tm.state()
            self.assertEqual((state["usage"], state["undeleted"], state["problem"]), (not fails, fails, None))
            tm.update_settings({"noticeShown": True})
            with self.subTest(fails=fails):
                if fails:  # turning it on deletes them first
                    self.assertEqual(tm.flush(), 0)
                    tm.update_settings({"usage": True})
                    tm.capture("app_opened")
                self.post.reset_mock()
                tm.flush()
                sent = [(e["event"], e["distinct_id"]) for call in self.post.call_args_list for e in call.args[0]]
                self.assertTrue(sent)
                self.assertNotIn("x", [event for event, _ in sent])
                self.assertEqual({who for _, who in sent}, {tm.settings()["id"]})
                self.assertNotEqual(tm.settings()["id"], old)

    def test_an_empty_list_that_cant_be_deleted_turns_nothing_off(self):
        """Nothing old is waiting, so the first run is like any other."""
        tm.OUTBOX.write_bytes(b"")
        with mock.patch.object(Path, "unlink", side_effect=PermissionError(13, "in use")):
            self.assertTrue(tm.settings()["usage"])

    def test_a_change_within_a_change_keeps_the_lock(self):
        self.queue()
        with tm._changing():
            for _ in range(2):  # the first one doesn't let go of it
                with mock.patch.object(fd, "file_lock", side_effect=AssertionError("it has it already")), tm._changing():
                    pass
            self.assertTrue(tm._held)
        self.assertFalse(tm._held)


if __name__ == "__main__":
    unittest.main()
