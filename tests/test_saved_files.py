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
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_autosync  # noqa: E402
import frame_devices as fd  # noqa: E402
import frame_existing  # noqa: E402
import frame_host  # noqa: E402
import frame_link  # noqa: E402
import frame_report  # noqa: E402
import frame_setup as fs  # noqa: E402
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

    @unittest.skipIf(os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0, "needs a file this user can't read")
    def test_an_old_copy_that_cant_be_read_is_in_nobodys_way(self):
        old = self.dir / "settings.json.damaged-20250101-000000"
        old.write_bytes(b"{")
        old.chmod(0)
        tm.SETTINGS.write_bytes(b"{")
        tm.update_settings({"usage": False})
        self.assertEqual((tm.state()["problem"], len(self.kept(tm.SETTINGS))), (None, 2))
        old.chmod(0o600)

    def test_an_opt_out_is_saved_even_if_the_outbox_cant_be_cleaned(self):
        self.queue()
        real = os.replace
        with mock.patch.object(os, "replace", side_effect=lambda a, b: self.fail_for_outbox(b) or real(a, b)):
            self.assertFalse(tm.update_settings({"usage": False})["usage"])
        self.assertEqual(tm.flush(), 2)
        self.assertEqual([e["properties"]["level"] for e in self.post.call_args.args[0]], ["compat", "diagnostics"])

    @staticmethod
    def fail_for_outbox(path):
        if Path(path) == tm.OUTBOX:
            raise PermissionError(13, "in use")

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

    @unittest.skipIf(os.name == "nt", "needs a symlink")
    def test_pending_deletion_when_the_outbox_target_is_away(self):
        self.queue()
        target = self.dir / "mounted"
        tm.OUTBOX.rename(self.dir / "away")
        tm.OUTBOX.symlink_to(target)
        self.assertTrue(tm.update_settings({"diagnostics": False})["undeleted"])
        with self.assertRaises(frame_host.CantReplace):
            tm.update_settings({"diagnostics": True})
        (self.dir / "away").rename(target)
        tm.flush()
        self.assertFalse(tm.enabled("diagnostics"))
        self.assertNotIn("diagnostics", [e["properties"]["level"] for c in self.post.call_args_list for e in c.args[0]])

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

    def test_recovering_copy_settings_uses_the_read_that_succeeded(self):
        path = self.dir / "auto-sync.json"
        saved = {"screenshots": True, "since": 100, "synced": {"d": {"shots": ["one"]}}}
        path.write_text(json.dumps(saved), encoding="utf-8")
        read = frame_host.load_saved
        with mock.patch.object(frame_host, "load_saved", side_effect=[(None, "busy"), (None, "busy"), read(path), read(path), read(path)]):
            sync = frame_autosync.AutoSync(*[mock.Mock()] * 6, path=path)
            with self.assertRaises(frame_host.CantReplace):
                sync.update({"clips": True})
        self.assertEqual(json.loads(path.read_bytes()), saved)
        sync.update({"clips": True})
        self.assertTrue(sync.enabled())
        self.assertEqual(json.loads(path.read_bytes())["synced"], saved["synced"])

    def test_copy_settings_checked_before_each_pass(self):
        path = self.dir / "auto-sync.json"
        sync = frame_autosync.AutoSync(*[mock.Mock(return_value=[])] * 4, lambda: "device", lambda: False, path=path)
        sync.update({"screenshots": True})
        path.write_bytes(b"{")
        with mock.patch.object(sync, "_pass", return_value=(0, 0, True)) as transfer:
            sync.tick()
            transfer.assert_not_called()
        self.assertFalse(sync.enabled())
        self.assertEqual(sync.state()["problem"], frame_host.DAMAGED)
        self.assertEqual(path.read_bytes(), b"{")

    def test_copy_worker_stops_if_the_file_changes(self):
        path = self.dir / 'auto-sync.json'
        for data, when in itertools.product((b'{', b'{"screenshots":false,"synced":{"frame":{"shots":"prior"}},"since":55}',
                                            b'{"screenshots":false}'), ('before', 'listing', 'saving')):
            with self.subTest(data=data, when=when):
                path.unlink(missing_ok=True)

                def listing(device):
                    if when == 'listing':
                        path.write_bytes(data)
                    return {'shots': [{'id': 'new', 'time': 101}]}

                save = mock.Mock(side_effect=lambda *_: path.write_bytes(data) if when == 'saving' else None)
                sync = frame_autosync.AutoSync(listing, save, mock.Mock(), mock.Mock(), lambda: 'frame', lambda: False,
                                               path=path, clock=lambda: 100, space=lambda _: 10**12)
                sync.update({'screenshots': True})
                if when == 'before':
                    path.write_bytes(data)
                sync.tick()
                sync.tick()
                self.assertEqual(save.call_count, int(when == 'saving'))
                self.assertFalse(sync.enabled())
                if b'synced' in data or data == b'{':
                    self.assertEqual(path.read_bytes(), data)
                    self.assertEqual(sync.state()['problem'], frame_host.DAMAGED)
                    sync.update({'clips': True})
                    self.assertIn(data, [p.read_bytes() for p in self.kept(path)])
                    self.assertFalse(sync.state()['screenshots'])
                else:
                    saved = json.loads(path.read_bytes())
                    self.assertFalse(saved['screenshots'])
                    if when == 'saving':
                        self.assertEqual(saved['synced']['frame']['shots'], ['new'])

    def test_copy_switch_survives_another_windows_check(self):
        for when in ('save', 'write'):
            with self.subTest(when=when):
                path = self.dir / (when + '.json')
                shots, copied = [], mock.Mock()

                def window(now):
                    return frame_autosync.AutoSync(lambda _: {'shots': shots}, copied, mock.Mock(), mock.Mock(),
                                                   lambda: 'frame', lambda: False, path=path,
                                                   clock=lambda: now, space=lambda _: 10**12)

                first = window(100)
                first.update({'screenshots': True})
                peer = window(105)
                save, write = first._save, Path.write_text
                checked = []

                def check():
                    if not checked:
                        checked.append(True)
                        peer.tick()

                def before_save(*args, **kwargs):
                    check()
                    return save(*args, **kwargs)

                def before_write(tmp, *args, **kwargs):
                    if tmp.name == path.with_suffix('.tmp').name:
                        check()
                    return write(tmp, *args, **kwargs)

                with (mock.patch.object(first, '_save', before_save) if when == 'save' else
                      mock.patch.object(Path, 'write_text', before_write)):
                    result = first.update({'screenshots': False})
                shots.append({'id': 'new', 'time': 120})
                first.tick()
                peer.tick()
                self.assertTrue(checked)
                self.assertIs(result['screenshots'], False)
                self.assertEqual(result['checked'], 105)
                self.assertIs(json.loads(path.read_bytes())['screenshots'], False)
                copied.assert_not_called()

    def test_unsaved_off_survives_a_peer_history_update_and_retries(self):
        for key in ('screenshots', 'clips'):
            with self.subTest(key=key):
                path = self.dir / (key + '.json')
                items, copied = [], mock.Mock()

                def window(now):
                    return frame_autosync.AutoSync(lambda _: {'shots': items}, copied, lambda _: {'clips': items}, copied,
                                                   lambda: 'frame', lambda: False, path=path,
                                                   clock=lambda: now, space=lambda _: 10**12)

                first = window(100)
                first.update({key: True})
                peer = window(105)
                with mock.patch.object(os, 'replace', side_effect=PermissionError(13, 'Denied')):
                    result = first.update({key: False})
                self.assertFalse(result[key])
                self.assertIn("Couldn't save", result['error'])
                self.assertTrue(json.loads(path.read_bytes())[key])
                peer.tick()
                items.append({'id': 'new', 'time': 120, 'kind': 'clip', 'idle': 90})
                with mock.patch.object(os, 'replace', side_effect=PermissionError(13, 'Denied')):
                    first.tick()
                    self.assertFalse(first.enabled())
                    self.assertTrue(first.state()['error'])
                first.tick()
                peer.tick()
                copied.assert_not_called()
                self.assertIsNone(first.state()['error'])
                saved = json.loads(path.read_bytes())
                self.assertFalse(saved[key])
                self.assertEqual(saved['checked'], 105)
                first.update({key: True})
                first.tick()
                copied.assert_called_once()

    def test_running_copy_worker_checks_switch_types(self):
        path = self.dir / 'auto-sync.json'
        copied = mock.Mock()
        sync = frame_autosync.AutoSync(lambda _: {'shots': [{'id': 'new', 'time': 120}]}, copied,
                                      mock.Mock(), mock.Mock(), lambda: 'frame', lambda: False,
                                      path=path, clock=lambda: 100, space=lambda _: 10**12)
        sync.update({'screenshots': True})
        damaged = json.dumps({**json.loads(path.read_bytes()), 'screenshots': 1}).encode()
        path.write_bytes(damaged)
        sync.tick()
        copied.assert_not_called()
        self.assertFalse(sync.enabled())
        self.assertEqual(sync.state()['problem'], frame_host.DAMAGED)
        self.assertEqual(path.read_bytes(), damaged)
        self.assertFalse(frame_host.damaged_copies(path))
        sync.update({'screenshots': False})
        self.assertIn(damaged, [p.read_bytes() for p in frame_host.damaged_copies(path)])

    def test_copying_new_screenshots(self):
        path = self.dir / "auto-sync.json"

        def start():
            return frame_autosync.AutoSync(*[mock.Mock(return_value=[])] * 4, lambda: "device", lambda: False, shots_folder=self.dir, clips_folder=self.dir, path=path)
        start().update({"screenshots": True})
        for locked, data in self.problems(path):
            sync = start()
            self.assertEqual((sync.state()["screenshots"], sync.enabled()), (False, False))
            self.assertTrue(sync.state()["problem"])
            sync.tick()
            self.stays(path, locked, data)
            for change in (lambda sync=sync: sync.update({"clips": True}), sync.copy_all, sync.resume) if locked else (lambda sync=sync: sync.update({"clips": True}),):
                self.changes(path, locked, data, change)
            if locked:  # readable by the time of the next change: what was chosen counts
                path.chmod(0o600)
                sync.update({"clips": True})
            self.assertEqual((sync.state()["screenshots"], sync.state()["clips"], sync.state()["problem"]), (locked, True, None))
            self.assertTrue(start().state()["clips"])
            path.write_bytes(data) if locked else None

    def test_copying_settings_from_a_newer_version(self):
        """Or damaged, or not readable any more, while the app runs."""
        path = self.dir / "auto-sync.json"
        sync = frame_autosync.AutoSync(*[mock.Mock(return_value=[])] * 4, lambda: "device", lambda: False, shots_folder=self.dir, clips_folder=self.dir, path=path)
        for text in (b'{"screenshots": true, "newer": 5}', b'{"screenshots": true, "synced": ["a"]}'):
            path.write_bytes(text)
            sync._s = sync._load()
            sync.update({"clips": True})
            self.assertFalse(sync.state()["screenshots"])
            self.assertIn(text, [p.read_bytes() for p in self.kept(path)])
        count = len(self.kept(path))
        sync.update({"clips": False})
        self.assertEqual(len(self.kept(path)), count)
        path.write_bytes(b"{")
        sync._save()
        self.assertEqual(path.read_bytes(), b"{")
        self.assertFalse(sync.enabled())
        sync.update({"screenshots": True})
        self.assertIn(b"{", [p.read_bytes() for p in self.kept(path)])
        self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["screenshots"])
        good = path.read_bytes()
        path.unlink()
        path.mkdir()
        sync._save()  # what's copied couldn't be remembered now, so copying stops until it can
        self.assertTrue(sync.state()["problem"])
        self.assertFalse(sync.enabled())
        with self.assertRaises(frame_host.CantReplace):
            sync.update({"clips": True})
        sync.tick()
        self.assertFalse(sync.enabled())
        path.rmdir()
        path.write_bytes(good)
        sync.tick()
        self.assertEqual((sync.state()["screenshots"], sync.state()["problem"]), (True, None))
        path.write_text('{"screenshots": ' + '{"a": ' * 300 + "1" + "}" * 301, encoding="utf-8")
        self.assertEqual(sync._load()["screenshots"], False)
        self.assertEqual(sync._problem, "it's damaged")

    def test_what_was_copied_isnt_copied_again_after_a_problem(self):
        """The user may have deleted it here since. With real passes: the settings can't be written, or not read for a moment."""
        path = self.dir / "auto-sync.json"
        for what in ("no copy of the old file", "unreadable for a moment"):
            with self.subTest(what):
                sync = frame_autosync.AutoSync(*[mock.Mock(return_value=[])] * 4, lambda: "device", lambda: False, shots_folder=self.dir, clips_folder=self.dir, path=path)
                passes = []

                def one_pass(device, shots, clips, since, revision, sync=sync, passes=passes, path=path, what=what):
                    passes.append(device)
                    sync._s["synced"].setdefault("device", {}).setdefault("shots", []).append("s0")
                    if "moment" in what:
                        path.rename(path.with_name("away"))
                        path.mkdir()
                    else:
                        path.write_bytes(b'{"screenshots": true, "newer": 5}')
                    sync._save()
                    return 0, 0, True
                path.write_bytes(b'{"screenshots": true, "since": 100}')
                sync._s = sync._load()
                with mock.patch.object(sync, "_pass", side_effect=one_pass):
                    if "copy" in what:
                        with mock.patch.object(frame_host.os, "open", side_effect=PermissionError(13, "Permission denied")):
                            revision = sync._revision
                            sync.tick()
                            self.assertGreater(sync._revision, revision)
                            with self.assertRaises(frame_host.CantReplace):
                                sync.update({"screenshots": True})
                            sync._manual_device = "device"  # Copy everything now was still waiting
                            for _ in range(3):
                                sync.tick()
                            sync._manual_device = None
                            self.assertEqual((len(passes), sync.enabled()), (1, False))
                            again = frame_autosync.AutoSync(*[mock.Mock(return_value=[])] * 4, lambda: "device", lambda: False, shots_folder=self.dir, clips_folder=self.dir, path=path)
                            with mock.patch.object(again, "_pass") as first:  # nor after a restart
                                again.tick()
                                first.assert_not_called()
                            self.assertEqual(sync.state()["problem"], frame_host.DAMAGED)
                        sync.update({"screenshots": True})
                    else:
                        sync.tick()
                        self.assertEqual((len(passes), sync.enabled(), bool(sync.state()["problem"])), (1, False, True))
                        path.rmdir()
                        path.with_name("away").rename(path)
                    with mock.patch.object(sync, "_pass", return_value=(0, 0, True)):
                        sync.tick()
                self.assertEqual((sync.state()["screenshots"], sync.state()["problem"]), (True, None))
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["synced"], {"device": {"shots": ["s0"]}})
                for kept in self.kept(path):
                    kept.unlink()

    def test_imported_apps(self):
        path = self.dir / "imported-apps.json"
        item = {"id": "a" * 16}
        with mock.patch.object(frame_existing, "_normalize_saved_item", side_effect=dict):
            def store(name):
                return {"version": frame_existing.STORE_VERSION, "targets": {f"device:{name}": {"items": [item], "updated_at": 1}}}
            frame_existing._save_store(store("one"))
            for locked, data in self.problems(path):
                if locked:
                    for read in (frame_existing.has_any_saved, frame_existing.needs_headset_lookup, frame_existing.list_imported):
                        with self.assertRaisesRegex(frame_existing.FrameError, "Your list of imported apps can't be read"):
                            read()
                else:
                    self.assertEqual(frame_existing.list_imported()["items"], [])
                self.stays(path, locked, data)
                self.changes(path, locked, data, lambda: frame_existing._save_store(store("two")))
            self.assertTrue(frame_existing.has_saved_for_device("one"))
            with mock.patch.object(frame_existing, "_normalize_saved_item", return_value=None):  # an item it doesn't know
                before = path.read_bytes()
                frame_existing._save_store(store("two"))
                self.assertIn(before, [p.read_bytes() for p in self.kept(path)])
            for kept in self.kept(path):
                kept.unlink()
            # One from a newer version of the app is kept too.
            newer = json.dumps({"version": frame_existing.STORE_VERSION + 1, "targets": {"device:one": {}}}).encode()
            path.write_bytes(newer)
            frame_existing._save_store(store("two"))
            self.assertEqual([p.read_bytes() for p in self.kept(path)], [newer])


KEY, OTHER = (f"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI{c * 43}" for c in "AB")
locked = unittest.skipIf(os.name == "nt" or hasattr(os, "geteuid") and os.geteuid() == 0, "needs a file this user can't read")


class ListOfHeadsets(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        env = mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": folder.name, "FRAME_CONTROL_DATA_DIR": folder.name})
        env.start()
        self.addCleanup(env.stop)
        # ssh itself would read the real ~/.ssh/config of whoever runs this.
        for name, stub in (("ssh_g", mock.Mock(return_value=("no-entry", 22, None, False))), ("effective_port", mock.Mock(return_value=22))):
            patch = mock.patch.object(frame_link if name == "ssh_g" else fd, name, stub)
            patch.start()
            self.addCleanup(patch.stop)
        self.path, self.config = self.dir / "devices.json", self.dir / "config"
        fs.write_managed_config("frame", "192.0.2.1", user="deck")
        self.reg = fd.Registry(path=self.path, config=self.config)
        self.reg.sync_from_config()
        self.id = self.reg.by_alias("frame")["id"]
        self.link = frame_link.Link(self.reg, env_alias=None, mux_base=[], control=None, apply=lambda *_: None, explain=str)

    @contextlib.contextmanager
    def unreadable(self):
        """-> what's in it, which has to stay."""
        before = self.path.read_bytes()
        self.path.chmod(0)
        try:
            yield before
        finally:
            self.path.chmod(0o600)
        self.assertEqual(self.path.read_bytes(), before)

    def act(self, action, **body):
        return frame_link.devices_action(self.link, {"action": action, "id": self.id, **body}, busy=lambda: 0, open_setup=mock.Mock(return_value="Terminal"))

    def kept(self):
        return [p.read_bytes() for p in self.dir.iterdir() if ".damaged-" in p.name]

    @locked
    def test_a_change_that_cant_be_saved_leaves_nothing_behind(self):
        changes = {"a login": lambda: self.act("update", user="another"), "an address": lambda: self.act("address-update", host="192.0.2.1", newHost="192.0.2.85"),
                   "removing it": lambda: self.act("remove", config=True), "another one": lambda: self.reg.add_device("frame-2", hosts=["192.0.2.9"]), "setup": lambda: self.act("setup", alias="frame"),
                   "pairing": lambda: fs.pair_devkit("192.0.2.9", link=self.link, ssh_dir=self.dir)}
        for what, change in changes.items():
            with self.subTest(what):
                before, config = self.reg.snapshot(), self.config.read_bytes()
                with self.unreadable(), self.assertRaises((fd.DeviceError, fs.SetupError)) as raised:
                    change()
                self.assertIn("can't be read, so nothing was changed in it", str(raised.exception))
                self.assertEqual((self.reg.snapshot(), self.config.read_bytes()), (before, config))
        self.act("update", user="another")  # readable again: the retry does all of it
        self.assertEqual((self.reg.get(self.id)["user"], fd.parse_blocks(fd.read_config())[0]["user"]), ("another", "another"))
        with mock.patch.object(os, "replace", side_effect=OSError(errno.ENOSPC, "No space left on device")), self.assertRaises(OSError):
            self.reg.update_device(self.id, name="Mine")
        self.assertEqual(self.reg.get(self.id)["name"], "Steam Frame")

    @locked
    def test_a_first_one_that_cant_be_saved_isnt_in_use(self):
        self.reg.remove_device(self.id)
        with self.unreadable():
            reg = fd.Registry(path=self.path, config=self.config)
            with self.assertRaises(fd.DeviceError):
                reg.add_device("frame-2")
            reg.record_network({"id": "n-1", "name": "home"})
            self.assertEqual((reg.devices(), reg.active()), ([], None))

    @locked
    def test_what_setup_saved_meanwhile_is_picked_up_later(self):
        self.link.watch_config()
        with self.unreadable():
            fs.write_managed_config("frame", "192.0.2.43", user="deck")
            self.link.watch_config()
        self.link.watch_config()
        self.assertEqual([a["host"] for a in self.reg.get(self.id)["addresses"]], ["192.0.2.43", "192.0.2.1"])

    def started_blind(self):
        """The app, started while the list couldn't be read. frame-2 is the saved choice. -> (its link, where commands go)"""
        self.reg.set_active(self.reg.add_device("frame-2", hosts=["192.0.2.9"])["id"])
        routes = []
        with self.unreadable():
            link = frame_link.Link(fd.Registry(path=self.path, config=self.config), env_alias=None, mux_base=[], control=None,
                                   apply=lambda alias, opts: routes.append((alias, next((o for o in opts if o.startswith("HostName=")), None))), explain=str)
            link.invalidate()
            link.routed = object()  # it's in use
            for _ in range(3):
                link.watch_config()
            self.assertEqual((routes[-1], link.active_device()["alias"], link.override), (("frame", "HostName=no-entry"), "frame", None))
        return link, routes

    @locked
    def test_the_headset_in_use_only_changes_with_the_route(self):
        """If the list couldn't be read when the app started. Commands and the page mean the same headset all the time."""
        link, routes = self.started_blind()
        self.assertEqual((routes[-1][0], link.active_device()["alias"]), ("frame", "frame"))  # readable, and not looked at yet
        with mock.patch.object(link, "work", return_value=True):  # an install keeps its headset
            link.watch_config()
            self.assertEqual((routes[-1][0], link.active_device()["alias"]), ("frame", "frame"))
        fs.write_managed_config("frame-3", "192.0.2.33")
        with mock.patch.object(os, "replace", side_effect=self.fails_for(self.path)), self.assertRaises(OSError):
            link.watch_config()  # also if the import fails then
        self.assertEqual((routes[-1], link.active_device()["alias"], link.override), (("frame-2", "HostName=192.0.2.9"), "frame-2", None))

    @locked
    def test_a_page_from_before_hears_that_the_list_cant_be_read(self):
        with self.unreadable():
            link = frame_link.Link(fd.Registry(path=self.path, config=self.config), env_alias=None, mux_base=[], control=None, apply=lambda *_: None, explain=str)
            with self.assertRaisesRegex(fd.DeviceError, "Your list of headsets can't be read"):
                frame_link.devices_action(link, {"action": "update", "id": self.id, "name": "Mine"}, open_setup=mock.Mock())

    def act_after_blind(self, action, alias):
        link, routes = self.started_blind()
        ids = {d["alias"]: d["id"] for d in self.reg.devices()}
        frame_link.devices_action(link, {"action": action, "id": ids[alias]}, open_setup=mock.Mock())
        self.assertEqual((routes[-1][0], link.active_device()["alias"]), ("frame-2", "frame-2"))
        return [d["alias"] for d in link.reg.devices()]

    @locked
    def test_a_headset_chosen_before_the_list_was_looked_at(self):
        self.assertEqual(self.act_after_blind("use", "frame-2"), ["frame", "frame-2"])

    @locked
    def test_a_headset_removed_before_the_list_was_looked_at(self):
        self.assertEqual(self.act_after_blind("remove", "frame"), ["frame-2"])

    @locked
    def test_a_moment_without_the_list_changes_nothing(self):
        """The connection stays, and so does an approval."""
        self.link.watch_config()
        before = self.link.gen, self.link.active_device()
        with self.unreadable():
            self.link.watch_config()
            self.assertEqual((self.link.gen, self.link.active_device()), before)
        self.link.watch_config()
        self.assertEqual((self.link.gen, self.link.active_device()), before)

    def test_an_import_that_keeps_failing_is_said_once(self):
        """And tried again later, without a new copy of a damaged list each time."""
        self.link.watch_config()
        fs.write_managed_config("frame-2", "192.0.2.9")
        self.path.write_bytes(b"{")
        with mock.patch.object(os, "replace", side_effect=self.fails_for(self.path)):
            with self.assertRaises(OSError):
                self.link.watch_config()
            with mock.patch.object(self.reg, "sync_from_config", side_effect=self.reg.sync_from_config) as sync:
                self.link.watch_config()
                sync.assert_not_called()
                for _ in range(3):
                    self.link.import_again = 0
                    self.link.watch_config()
                self.assertEqual(sync.call_count, 3)
        self.assertEqual(self.kept(), [b"{"])
        self.link.import_again = 0
        self.link.watch_config()
        self.assertEqual(sorted(d["alias"] for d in self.reg.devices()), ["frame", "frame-2"])

    @locked
    def test_looking_again_leaves_no_keys_behind(self):
        (self.dir / "known_hosts").write_text(f"192.0.2.1 {KEY}\n", encoding="utf-8")
        self.path.unlink()
        reg = fd.Registry(path=self.path, config=self.config)
        pins = self.dir / fd.PIN_DIR
        with mock.patch.object(os, "replace", side_effect=self.fails_for(self.path)):
            for _ in range(3):
                with self.assertRaises(OSError):
                    reg.sync_from_config()
        self.assertEqual((list(pins.iterdir()), reg.devices(), self.path.exists()), ([], [], False))
        reg.sync_from_config()
        with self.unreadable():
            reg = fd.Registry(path=self.path, config=self.config)
            for _ in range(3):
                self.assertIsNone(reg.sync_from_config())
        self.assertTrue(reg.look())
        self.assertEqual([p.name for p in pins.iterdir()], [reg.by_alias("frame")["id"]])

    @staticmethod
    def fails_for(path):
        real = os.replace

        def replace(a, b):
            if Path(b) == path:
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(a, b)
        return replace

    def test_failed_import_keeps_an_edit_to_the_first_of_two_new_keys(self):
        for n in (18, 17):
            fs.write_managed_config(f"frame-{n}", f"192.0.2.{n}")
        (self.dir / "known_hosts").touch()
        pins, edited = fd.pin_dir(), {}

        def lookup(flag, host, *args):
            if host == "192.0.2.18":
                first, = pins.iterdir()
                edited[first] = b"# saved elsewhere\n" + first.read_bytes()
                copy = pins / "replacement"
                copy.write_bytes(edited[first])
                copy.replace(first)
            return mock.Mock(stdout=f"{host} {KEY}\n")

        with mock.patch.object(fd, "_keygen", lookup), mock.patch.object(self.reg, "_replace", return_value="full"):
            self.assertIsNone(self.reg.sync_from_config())
        self.assertTrue(edited)
        self.assertEqual({p: p.read_bytes() for p in pins.iterdir()}, edited)

    @locked
    def test_deferred_recovery_never_routes_a_managed_headset_as_a_bare_alias(self):
        fd.pin_key(self.id, *KEY.split())
        (self.dir / 'known_hosts').write_text(f'192.0.2.1 {OTHER}\n')
        for folder, mode in ((fd.pin_dir(), 0), (self.dir, 0o500)):
            with self.subTest(folder=folder):
                self.path.write_bytes(b'{')
                reg = fd.Registry(self.path, self.config)
                link = frame_link.Link(reg, env_alias='frame', mux_base=[], control=None, apply=lambda *_: None, explain=str)
                for copy in self.dir.glob('devices.json.damaged-*'):
                    copy.unlink()
                folder.chmod(mode)
                try:
                    link.watch_config()
                    self.assertIsNone(reg.by_alias('frame'))
                    for _ in range(2):
                        link.invalidate()
                        self.assertIn('HostName=no-headset.invalid', link.applied[1])
                        link.watch_config()
                finally:
                    folder.chmod(0o700)
                link.import_again = 0
                link.watch_config()
                self.assertIn('StrictHostKeyChecking=yes', link.applied[1])
                self.assertFalse(fd.pinned(reg.by_alias('frame')['id']))

    def page_post(self, path, body, meant=None):
        import server
        handler, sent = server.Handler.__new__(server.Handler), []
        raw = json.dumps(body).encode()
        handler.path, handler.rfile, handler.headers = path, io.BytesIO(raw), {'Content-Length': str(len(raw))}
        if meant:
            handler.headers['X-Frame-Device'] = meant
        handler.local_request = lambda: True
        handler.send_json = lambda obj, status=200: sent.append((status, obj))
        with mock.patch.multiple(server, LINK=self.link, LOCAL=False, terminal=mock.DEFAULT) as calls:
            handler.do_POST()
            calls['terminal'].assert_not_called()
        return sent[0][0]

    def recovering_link(self):
        fd.pin_key(self.id, *KEY.split())
        (self.dir / 'known_hosts').write_text(f'192.0.2.1 {OTHER}\n')
        self.path.write_bytes(b'{')
        self.reg = fd.Registry(self.path, self.config)
        self.link = frame_link.Link(self.reg, env_alias='frame', mux_base=[], control=None, apply=lambda *_: None, explain=str)

    @locked
    def test_open_waits_for_the_saved_headset_before_the_first_attempt(self):
        self.recovering_link()
        self.path.with_name('devices.json.damaged-previous').write_bytes(b'{')
        self.dir.chmod(0o500)
        try:
            with mock.patch.object(threading.Thread, 'start'):
                self.link.start()
            with self.assertRaises(OSError):
                self.link.watch_config()
            # Startup publishes the safe route before the connector's first attempt.
            self.assertEqual(self.link.snapshot()['attempt'], 0)
            self.assertEqual(self.link.snapshot()['device'], self.link.public_device(self.link.NONE))
            self.assertIn('HostName=no-headset.invalid', self.link.applied[1])
            for what in ('terminal', 'sftp', 'reboot'):
                with self.subTest(what=what):
                    self.assertEqual(self.page_post('/api/open', {'what': what}), 400)
        finally:
            self.dir.chmod(0o700)

    @locked
    def test_local_privacy_changes_during_recovery(self):
        self.recovering_link()
        folder = fd.pin_dir()
        folder.chmod(0)
        try:
            self.link.watch_config()
            self.link.invalidate()
            shown = self.link.snapshot()['device']['id']
            with mock.patch.multiple(tm, STATE=self.dir, SETTINGS=self.dir / 'settings.json', OUTBOX=self.dir / 'outbox.jsonl', SENT=self.dir / 'sent.jsonl'), \
                    mock.patch.object(tm, 'post') as post:
                tm.update_settings({'usage': True, 'noticeShown': True})
                self.assertEqual(self.page_post('/api/telemetry', {'usage': False}, shown), 200)
                self.assertFalse(tm.settings()['usage'])
                self.assertEqual(self.page_post('/api/telemetry', {'usage': False}, 'previous'), 200)
                self.assertFalse(tm.capture('app_opened'))
                tm.flush()
                post.assert_not_called()
            self.assertEqual(shown, self.link.active_device()['id'])
            self.assertEqual(self.page_post('/api/open', {'what': 'terminal'}, shown), 400)
        finally:
            folder.chmod(0o700)

    @locked
    def test_resume_after_another_copy_recovers_the_headset(self):
        self.recovering_link()
        folder = fd.pin_dir()
        folder.chmod(0)
        try:
            self.link.watch_config()
            self.link.invalidate()
            self.link.kicks.clear()
        finally:
            folder.chmod(0o700)
        with mock.patch.object(fd, '_keygen', return_value=mock.Mock(stdout=f'host {KEY}\n')):
            other = fd.Registry(self.path, self.config)
            self.assertTrue(other.sync_from_config())
        self.link.import_again = 0
        with mock.patch.object(self.link, 'work', return_value=1):
            self.link.watch_config()
            self.assertIn('HostName=no-headset.invalid', self.link.applied[1])
            self.assertIn('HostName=no-headset.invalid', self.link.named_route()[1])
        self.link.watch_config()
        self.link.watch_config()
        self.assertEqual(self.link.kicks, ['switch'])
        self.assertEqual(self.link.snapshot()['device']['id'], other.by_alias('frame')['id'])
        self.assertIn('StrictHostKeyChecking=yes', self.link.applied[1])

    def test_journal_precedes_each_pin_install(self):
        (self.dir / 'known_hosts').touch()
        fs.write_managed_config('frame', '192.0.2.17', user='deck')
        fs.write_managed_config('polar', '192.0.2.18')
        replace = os.replace
        for operation in ('import', 'trust'):
            with self.subTest(operation=operation):
                if operation == 'trust':
                    fd.pin_key(self.id, *KEY.split())
                    self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
                before = self.path.read_bytes(), {p: p.read_bytes() for p in fd.pin_dir().iterdir()}
                seen = set()

                def publish(source, target):
                    if target == self.reg._pin_journal:
                        _, entries = json.loads(Path(source).read_bytes())
                        for did, *_ in entries:
                            if did not in seen:
                                self.assertNotIn(OTHER.encode(), fd.known_hosts(did).read_bytes() if fd.known_hosts(did).exists() else b'')
                                seen.add(did)
                        if len(seen) == (2 if operation == 'import' else 1):
                            raise PermissionError('Cannot publish intent')
                    return replace(source, target)

                with mock.patch.object(fd, '_keygen', return_value=mock.Mock(stdout=f'host {OTHER}\n')), \
                        mock.patch.object(os, 'replace', publish), self.assertRaises(PermissionError):
                    self.reg.sync_from_config() if operation == 'import' else self.trust_other_key()
                self.assertTrue(fd.Registry(self.path, self.config).pins_ready())
                self.assertEqual((self.path.read_bytes(), {p: p.read_bytes() for p in fd.pin_dir().iterdir()}), before)

    def test_registry_publication_commits_the_key_before_cleanup(self):
        fd.pin_key(self.id, *KEY.split())
        self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
        stamp, replace, committed = self.reg._file_stamp, os.replace, False

        def publish(source, target):
            nonlocal committed
            replace(source, target)
            if target == self.path:
                committed = True

        def check():
            if committed:
                raise PermissionError('Cannot stat the new registry')
            return stamp()

        with mock.patch.object(os, 'replace', publish), mock.patch.object(self.reg, '_file_stamp', check):
            self.trust_other_key()
        self.assertTrue(committed)
        self.assertIn(OTHER.encode(), fd.known_hosts(self.id).read_bytes())
        self.assertEqual(fd.Registry(self.path, self.config).recorded_keys('frame'), [fd.fingerprint(OTHER.split()[1])])

    @locked
    def test_pending_key_is_unavailable_to_devices_and_terminal_setup(self):
        fd.pin_key(self.id, *KEY.split())
        self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
        pin = fd.known_hosts(self.id)

        def unavailable():
            self.dir.chmod(0)
            raise PermissionError('Interrupted')

        try:
            with mock.patch.object(self.reg, '_replace', unavailable), self.assertRaises(OSError):
                self.trust_other_key()
        finally:
            self.dir.chmod(0o700)
        pin.parent.chmod(0o500)
        try:
            self.assertFalse(self.reg.pins_ready())
            view = frame_link.devices_view(self.link)['devices'][0]
            self.assertEqual((view['pinned'], view['keys']), (False, []))
            with mock.patch.object(self.link, 'scan_route', return_value=[]), \
                    mock.patch.object(self.link, '_scan_one', return_value=((*OTHER.split(), fd.fingerprint(OTHER.split()[1])), '')), \
                    self.assertRaisesRegex(fd.DeviceError, 'recover'):
                self.link.scan_identity(self.id)
            with mock.patch('frame_discovery.discover_devkit', return_value=[]), \
                    mock.patch.object(frame_link, 'probe', return_value={'state': 'timeout', 'detail': ''}), \
                    mock.patch.object(frame_link.frame_network, 'local_ip', return_value=None), \
                    mock.patch.object(frame_link.frame_network, 'neighbour_cache', return_value=[]), \
                    mock.patch.object(frame_link.frame_network, 'local_scan_candidates', return_value=[]), \
                    self.assertRaisesRegex(fd.DeviceError, 'recover'):
                frame_link.mdns_find(self.link, self.id)
            fc = fs.frame_connect
            with mock.patch.multiple(fc, FRAME_ALIAS='frame', CONFIG=self.config), mock.patch.object(fc, 'say') as say, \
                    mock.patch.object(fc, 'pick_host') as find, self.assertRaises(SystemExit) as stopped:
                fc.main([])
            self.assertEqual(stopped.exception.code, fc.KEY_PROBLEM)
            self.assertIn('recover', str(say.call_args_list))
            find.assert_not_called()
            with self.assertRaisesRegex(OSError, 'recover'):
                fc.paired_headset('192.0.2.1')
        finally:
            pin.parent.chmod(0o700)
        self.assertTrue(self.reg.pins_ready())
        self.assertIn(KEY.encode(), pin.read_bytes())

    @locked
    def test_reconcile_interrupted_key_saves_before_routing(self):
        (self.dir / 'known_hosts').touch()
        pin = fd.known_hosts(self.id)
        for operation in ('import', 'trust', 'without links', 'edited'):
            with self.subTest(operation=operation):
                if operation == 'import':
                    fs.write_managed_config('frame', '192.0.2.17', user='deck')
                    save = self.reg.sync_from_config
                else:
                    fd.pin_key(self.id, *KEY.split())
                    self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
                    save = self.trust_other_key
                before = self.path.read_bytes()
                original = (pin.stat().st_ino, pin.read_bytes()) if pin.exists() else None

                def unavailable():
                    self.assertIn(OTHER.encode(), pin.read_bytes())
                    self.dir.chmod(0)
                    raise PermissionError('Folder unavailable')

                try:
                    links = mock.patch.object(fd, '_link_pin', return_value=False) if operation == 'without links' else contextlib.nullcontext()
                    with links, mock.patch.object(fd, '_keygen', return_value=mock.Mock(stdout=f'host {OTHER}\n')), \
                            mock.patch.object(self.reg, '_replace', unavailable), self.assertRaises(OSError):
                        save()
                finally:
                    self.dir.chmod(0o700)
                if operation == 'edited':
                    pin.write_bytes(b'# changed while away\n')
                    original = pin.stat().st_ino, pin.read_bytes()
                reg = fd.Registry(self.path, self.config)
                link = frame_link.Link(reg, env_alias='frame', mux_base=[], control=None, apply=lambda *_: None, explain=str)
                with mock.patch.object(threading.Thread, 'start'):
                    link.start()
                self.assertEqual((pin.stat().st_ino, pin.read_bytes()) if pin.exists() else None, original)
                self.assertEqual(self.path.read_bytes(), before)
                if operation != 'edited':
                    self.assertEqual(list(pin.parent.iterdir()), [pin] if original else [])
                self.assertIn('HostName=192.0.2.1', link.applied[1])

    def test_a_committed_key_survives_interrupted_cleanup(self):
        fd.pin_key(self.id, *KEY.split())
        self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
        unlink = Path.unlink

        def busy(path, *args, **kwargs):
            if path == self.reg._pin_journal:
                raise PermissionError('Busy')
            return unlink(path, *args, **kwargs)

        with mock.patch.object(Path, 'unlink', busy):
            self.trust_other_key()
        self.assertTrue(self.reg._pin_journal.exists())
        fresh = fd.Registry(self.path, self.config)
        self.assertFalse(self.reg._pin_journal.exists())
        self.assertEqual(fresh.recorded_keys('frame'), [fd.fingerprint(OTHER.split()[1])])
        self.assertIn(OTHER.encode(), fd.known_hosts(self.id).read_bytes())

    def test_failed_save_needs_no_open_to_restore_keys(self):
        (self.dir / 'known_hosts').touch()
        pin = fd.known_hosts(self.id)
        for operation in ('import', 'trust'):
            with self.subTest(operation=operation):
                if operation == 'import':
                    fs.write_managed_config('frame', '192.0.2.17', user='deck')
                    fs.write_managed_config('polar', '192.0.2.18')
                    save = self.reg.sync_from_config
                else:
                    fd.pin_key(self.id, *KEY.split())
                    self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
                    save = self.trust_other_key
                before = self.path.read_bytes(), {p: p.read_bytes() for p in fd.pin_dir().iterdir()}
                failure = OSError(errno.EMFILE, 'Too many open files')
                reads = mock.patch.object(Path, 'read_bytes', side_effect=failure)

                def full():
                    self.assertIn(OTHER.encode(), pin.read_bytes())
                    reads.start()
                    raise failure

                try:
                    with mock.patch.object(fd, '_keygen', return_value=mock.Mock(stdout=f'host {OTHER}\n')), \
                            mock.patch.object(self.reg, '_replace', full), self.assertRaises(OSError):
                        save()
                finally:
                    reads.stop()
                self.assertEqual((self.path.read_bytes(), {p: p.read_bytes() for p in fd.pin_dir().iterdir()}), before)

    def test_import_recovery_and_replacement_without_hard_links(self):
        (self.dir / 'known_hosts').touch()
        with mock.patch.object(os, 'link', side_effect=OSError(getattr(errno, "EOPNOTSUPP", errno.EPERM), "No hard links")), \
                mock.patch.object(fd, '_keygen', return_value=mock.Mock(stdout=f'host {KEY}\n')):
            self.path.unlink()
            for damaged in (False, True):
                if damaged:
                    self.path.write_bytes(b'{')
                self.reg = fd.Registry(self.path, self.config)
                self.link.reg = self.reg
                self.assertTrue(self.reg.sync_from_config())
                self.id = self.reg.by_alias('frame')['id']
                self.assertEqual(fd.pinned_entries(self.id)[0][1], KEY.split()[1])
            pin = fd.known_hosts(self.id)
            before = pin.read_bytes(), pin.lstat().st_ino
            with mock.patch.object(self.reg, '_replace', return_value='Disk full'), self.assertRaises(fd.DeviceError):
                self.trust_other_key()
            self.assertEqual((pin.read_bytes(), pin.lstat().st_ino), before)
            self.trust_other_key()
            self.assertEqual(fd.pinned_entries(self.id)[0][1], OTHER.split()[1])

    def test_a_no_link_install_never_opens_the_active_key_for_writing(self):
        pin = fd.known_hosts(self.id)
        real_open = os.open

        def check(path, flags, *args, **kwargs):
            if Path(path) == pin:
                self.assertFalse(flags & (os.O_CREAT | os.O_WRONLY | os.O_RDWR))
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(fd, '_link_pin', return_value=False), mock.patch.object(os, 'open', check):
            self.trust_other_key()
            before = pin.read_bytes()
            with fd._prepared_pin(['another save']) as tmp, self.assertRaises(FileExistsError):
                fd._install_new_pin(Path(tmp), pin)
            self.assertEqual(pin.read_bytes(), before)

    def test_a_later_edit_before_the_final_key_stamp_survives_recovery(self):
        pin = fd.known_hosts(self.id)
        replace = os.replace
        for links in (True, False):
            for delete in (True, False):
                with self.subTest(links=links, delete=delete):
                    fd.pin_key(self.id, *KEY.split())
                    self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])

                    def interrupted(source, target):
                        if target == self.reg._pin_journal and pin.exists() and OTHER.encode() in pin.read_bytes():
                            pin.unlink() if delete else pin.write_bytes(b'')
                            raise PermissionError('Interrupted')
                        return replace(source, target)

                    fallback = contextlib.nullcontext() if links else mock.patch.object(fd, '_link_pin', return_value=False)
                    with fallback, mock.patch.object(os, 'replace', interrupted), self.assertRaises(PermissionError):
                        self.trust_other_key()
                    self.assertTrue(fd.Registry(self.path, self.config).pins_ready())
                    self.assertEqual(None if not pin.exists() else pin.read_bytes(), None if delete else b'')

    @locked
    def test_deleting_a_failed_replacement_is_not_a_restore_request(self):
        pin = fd.known_hosts(self.id)
        self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
        for links, symlink in itertools.product((True, False), repeat=2):
            with self.subTest(links=links, symlink=symlink):
                fd.pin_key(self.id, *KEY.split())
                if symlink:
                    pin.replace(pin.with_name('.original'))
                    pin.symlink_to('.original')

                def full():
                    pin.parent.chmod(0o500)
                    return 'Full'

                fallback = contextlib.nullcontext() if links else mock.patch.object(fd, '_link_pin', return_value=False)
                try:
                    with fallback, mock.patch.object(self.reg, '_replace', full), self.assertRaises(OSError):
                        self.trust_other_key()
                    self.assertIn(OTHER.encode(), pin.read_bytes())
                finally:
                    pin.parent.chmod(0o700)
                pin.unlink()
                self.assertTrue(fd.Registry(self.path, self.config).pins_ready())
                self.assertFalse(os.path.lexists(pin))

    @unittest.skipIf(os.name == 'nt', 'uses the POSIX no-link fallback')
    def test_moving_evidence_survives_a_full_volume(self):
        fd.pin_key(self.id, *KEY.split())
        self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
        pin = fd.known_hosts(self.id)
        pin.chmod(0o400)
        before, replace, write = fd._pin_state(pin), os.replace, Path.write_text

        def no_restore(source, target):
            if target == pin:
                raise OSError(errno.ENOSPC, 'Full')
            return replace(source, target)

        def no_journal(path, *args, **kwargs):
            if path.name.endswith('.pins.tmp') and not pin.exists():
                raise OSError(errno.ENOSPC, 'Full')
            return write(path, *args, **kwargs)

        with mock.patch.object(fd, '_link_pin', return_value=False), mock.patch.object(os, 'replace', no_restore), \
                mock.patch.object(Path, 'write_text', no_journal), \
                mock.patch.object(fd, '_rename_new_pin', side_effect=OSError(errno.ENOSPC, 'Full')), \
                self.assertRaisesRegex(OSError, 'Full'):
            self.trust_other_key()
        self.assertFalse(pin.exists())
        self.assertTrue(fd.Registry(self.path, self.config).pins_ready())
        self.assertEqual(fd._pin_state(pin), before)

    def test_frozen_commands_keep_the_reconciled_key_until_ssh_reads_it(self):
        import server_ssh
        fd.pin_key(self.id, *KEY.split())
        opts = self.link.first_route(self.reg.get(self.id))
        frozen = ['ssh', *opts, 'frame']
        opened = []

        def dispatch(argv, **kwargs):
            fd.pin_key(self.id, *OTHER.split())
            name = next(o.split('=', 1)[1] for o in argv if o.startswith('UserKnownHostsFile='))
            opened.append(Path(name.strip('"')))
            self.assertIn(KEY.encode(), opened[-1].read_bytes())
            return subprocess.CompletedProcess([], 0, 'ok', '')

        with mock.patch.object(server_ssh, 'LINK', self.link), mock.patch.object(frame_host, 'run_ssh', dispatch):
            self.assertEqual(server_ssh.ssh('true', route=frozen), 'ok')
        self.assertFalse(opened[0].exists())
        self.assertIn(OTHER.encode(), fd.known_hosts(self.id).read_bytes())

    @unittest.skipIf(os.name == 'nt', 'uses POSIX record locks')
    def test_readers_exclude_another_window_until_they_finish_with_the_pin(self):
        fd.pin_key(self.id, *KEY.split())
        fc, device = fs.frame_connect, self.reg.get(self.id)
        probe = """import fcntl, sys
with open(sys.argv[1], 'a+') as lock:
    try:
        fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('locked')
"""
        for name, action in [('pinned', lambda: self.link.settle_pin(device)),
                             ('pinned_keys', lambda: self.link.learn(device, '192.0.2.1', {'id': 'net'}, 1)),
                             ('pinned_keys', lambda: frame_link.devices_view(self.link)),
                             ('pinned_entries', lambda: fc.paired_headset('192.0.2.1'))]:
            read, checks = getattr(fd, name), []

            def check(*args):
                checks.append(subprocess.check_output([sys.executable, '-I', '-c', probe, str(self.path) + '.lock'],
                                                      text=True, timeout=10).strip())
                return read(*args)

            with self.subTest(name=name), mock.patch.multiple(fc, FRAME_ALIAS='frame', CONFIG=self.config), \
                    mock.patch.object(fd, name, check):
                action()
                self.assertEqual(set(checks), {'locked'})
        self.assertEqual(fd.Registry(self.path).recorded_keys('frame'), [fd.fingerprint(KEY.split()[1])])

    def test_android_and_transfer_helpers_keep_the_selected_key(self):
        import frame_android as android
        import frame_android_data
        import frame_backup
        import frame_titles
        import server
        upload = str(self.dir / 'upload')
        Path(upload).write_bytes(b'payload')
        opened = []

        def dispatch(argv, **kwargs):
            fd.pin_key(self.id, *OTHER.split())  # a peer changes the live file before the child reads it
            if argv[0] == 'rsync':
                argv = shlex.split(argv[argv.index('-e') + 1])
            self.assertIn('StrictHostKeyChecking=yes', argv)
            self.assertIn('HostKeyAlias=' + fd.host_key_alias(self.id), argv)
            path = Path(next(a.split('=', 1)[1].strip('"') for a in argv if a.startswith('UserKnownHostsFile=')))
            opened.append(path)
            self.assertIn(KEY.encode(), path.read_bytes())
            return subprocess.CompletedProcess(argv, 0, b'', b'')

        for name, call in [('library', lambda: android.ssh('test')), ('backup', lambda: frame_backup._ssh('test')),
                           ('data', lambda: frame_android_data._stream('test')),
                           ('scp', lambda: android._copy(upload, 'dest')), ('rsync', lambda: android._copy(upload, 'dest')),
                           ('tree', lambda: frame_titles._copy_tree(str(self.dir), 'dest'))]:
            with self.subTest(helper=name):
                fd.pin_key(self.id, *KEY.split())
                opts = self.link.first_route(self.reg.get(self.id))
                with mock.patch.multiple(android, FRAME='frame', SSH_OPTS=opts), mock.patch.object(server, 'LINK', self.link), \
                        mock.patch.object(frame_host, 'run_ssh', side_effect=dispatch) as run, \
                        mock.patch.object(android.shutil, 'which', return_value='rsync' if name in ('rsync', 'tree') else None), \
                        mock.patch.object(frame_titles, 'ssh'):
                    call()
                    run.assert_called_once()
                    self.assertFalse(opened[-1].exists())
                    with mock.patch.object(self.reg, 'pins_ready', return_value=False), self.assertRaisesRegex(server.Failure, 'recover'):
                        call()
                    run.assert_called_once()

    def test_missing_client_is_reported_for_a_saved_headset(self):
        import server
        fd.pin_key(self.id, *KEY.split())
        with mock.patch.object(server, 'LINK', self.link), mock.patch.object(frame_host, 'which', return_value=None), \
                mock.patch.object(frame_host, 'open_terminal') as launch:
            for what, program in [('terminal', 'ssh'), ('sftp', 'sftp'), ('reboot', 'ssh')]:
                with self.subTest(what=what):
                    with self.assertRaisesRegex(server.Failure, program) as error:
                        server.open_thing({'what': what})
                    self.assertEqual(error.exception.status, 400)
                    launch.assert_not_called()

    def test_terminal_reads_the_selected_key_after_the_launcher_returns(self):
        import server
        with mock.patch.object(server, 'LINK', self.link), mock.patch.object(frame_host, 'which', return_value='client'), \
                mock.patch.object(server, 'terminal', return_value='Terminal') as launch:
            for what, program in [('terminal', 'ssh'), ('sftp', 'sftp'), ('reboot', 'ssh')]:
                with self.subTest(what=what):
                    fd.pin_key(self.id, *KEY.split())
                    server.open_thing({'what': what})
                    argv = launch.call_args.args[0]
                    fd.pin_key(self.id, *OTHER.split())
                    opened = []

                    def run(command):
                        self.assertEqual(command[0], program)
                        self.assertIn('StrictHostKeyChecking=yes', command)
                        self.assertNotIn('StrictHostKeyChecking=accept-new', command)
                        self.assertIn('HostKeyAlias=' + fd.host_key_alias(self.id), command)
                        name = next(o.split('=', 1)[1] for o in command if o.startswith('UserKnownHostsFile='))
                        opened.append(Path(name.strip('"')))
                        self.assertIn(KEY.encode(), opened[-1].read_bytes())
                        return 0

                    with mock.patch.object(subprocess, 'call', run), self.assertRaises(SystemExit) as exit_:
                        frame_host.main(argv[argv.index('session'):])
                    self.assertEqual(exit_.exception.code, 0)
                    self.assertFalse(opened[0].parent.exists())
            launch.side_effect = server.Failure('No terminal')
            with self.assertRaisesRegex(server.Failure, 'No terminal'):
                server.open_thing({'what': 'terminal'})
            argv = launch.call_args.args[0]
            self.assertFalse(Path(argv[argv.index('session') + 1]).exists())

    def _selected_copy(self, argv):
        self.assertIn('StrictHostKeyChecking=yes', argv)
        self.assertNotIn('StrictHostKeyChecking=accept-new', argv)
        self.assertIn('HostKeyAlias=' + fd.host_key_alias(self.id), argv)
        name = next(a.split('=', 1)[1] for a in argv if a.startswith('UserKnownHostsFile='))
        saved = Path(name.strip('"').replace('%%', '%'))
        self.assertNotEqual(saved, fd.known_hosts(self.id))
        self.assertIn(KEY.encode(), saved.read_bytes())
        return saved

    def test_view_tunnels_keep_the_key_until_exit_even_when_retargeted(self):
        import server
        import frame_macview
        import frame_pcview
        for cls in (frame_macview.MacView, frame_pcview.PCView):
            with self.subTest(view=cls.__name__), mock.patch.object(server, 'LINK', self.link):
                fd.pin_key(self.id, *KEY.split())
                view = cls(['ssh'], mock.Mock(), 'frame', open_tunnel=server.macview.open_tunnel)
                view.retarget('frame', self.link.first_route(self.reg.get(self.id)))
                view.prefer_usb = False
                view.port = 47000
                waiting, exited = threading.Event(), threading.Event()
                proc = mock.Mock()
                proc.poll.return_value = None

                def wait():
                    proc.reaper = threading.current_thread()
                    waiting.set()
                    exited.wait(5)

                proc.wait.side_effect = wait
                with mock.patch.object(subprocess, 'Popen', return_value=proc) as start, \
                        mock.patch.object(view, '_probe', return_value=True), mock.patch.object(view, '_supervise'), \
                        mock.patch.object(frame_macview.time, 'sleep'):
                    with mock.patch.object(self.reg, 'pins_ready', return_value=False), self.assertRaisesRegex(frame_macview.MacViewError, 'recover'):
                        view.ensure_tunnel()
                    start.assert_not_called()
                    view.ensure_tunnel()
                try:
                    self.assertIn(proc, server._live_tunnels)
                    fd.known_hosts(self.id).write_text(OTHER)
                    argv = start.call_args.args[0]
                    self.assertIn('ControlPath=none', argv)
                    saved = self._selected_copy(argv)
                    view.retarget('another', [])
                    proc.terminate.assert_called_once()
                    self.assertTrue(saved.exists())
                    self.assertTrue(waiting.wait(3))
                finally:
                    exited.set()
                proc.reaper.join(3)
                self.assertNotIn(proc, server._live_tunnels)
                self.assertFalse(saved.exists())

    def test_observation_owns_the_key_after_start_and_releases_it_on_failure(self):
        import server
        import frame_power
        fd.pin_key(self.id, *KEY.split())
        opts = self.link.first_route(self.reg.get(self.id))
        power = frame_power.Observation()
        ready, proceed = threading.Event(), threading.Event()
        request = {'action': 'start', 'preset': 'minute'}

        def collect(*args, **kwargs):
            ready.set()
            proceed.wait(5)
            raise OSError('Stopped')

        with mock.patch.multiple(server, LINK=self.link, FRAME='frame', SSH=['ssh', *opts], _power=power), \
                mock.patch.object(frame_power.sampler, 'LOCK', self.dir / 'smoke'), \
                mock.patch.object(frame_power.sampler, 'stream_report', side_effect=collect) as stream:
            with mock.patch.object(self.reg, 'pins_ready', return_value=False), self.assertRaisesRegex(server.Failure, 'recover'):
                server.power_action(request)
            stream.assert_not_called()
            with mock.patch.object(threading.Thread, 'start', side_effect=RuntimeError('No worker')), \
                    mock.patch.object(power, 'start', wraps=power.start) as start, self.assertRaisesRegex(RuntimeError, 'No worker'):
                server.power_action(request)
            failed = next(a.split('=', 1)[1] for a in start.call_args.args[1] if a.startswith('UserKnownHostsFile='))
            self.assertFalse(Path(failed.strip('"').replace('%%', '%')).exists())
            state = server.power_action(request)
            try:
                self.assertTrue(ready.wait(3))
                self.assertEqual(state['headset']['deviceId'], self.id)
                fd.known_hosts(self.id).write_text(OTHER)
                saved = self._selected_copy(stream.call_args.args[0])
            finally:
                proceed.set()
                power.thread.join(3)
            self.assertFalse(power.running)
            self.assertFalse(saved.exists())

    def test_keep_awake_and_panel_scripts_get_the_checked_route(self):
        import server
        import frame_agent
        for name, args in [('keep-awake.sh', ['status']), ('panel-on-frame.sh', ['example.id'])]:
            with self.subTest(script=name):
                fd.pin_key(self.id, *KEY.split())
                opts = self.link.first_route(self.reg.get(self.id))
                opened = []

                def run(argv, *, env, **kwargs):
                    self.assertEqual(env['FRAME_ALIAS'], 'frame')
                    fd.known_hosts(self.id).write_text(OTHER)
                    opened.append(self._selected_copy(shlex.split(env['FRAME_SSH_OPTS'])))
                    return subprocess.CompletedProcess(argv, 0, 'ok', '')

                with mock.patch.multiple(server, LINK=self.link, FRAME='frame', SSH=['ssh', *opts]), \
                        mock.patch.object(frame_agent.shutil, 'which', return_value='zsh'), \
                        mock.patch.object(subprocess, 'run', side_effect=run) as launch:
                    with mock.patch.object(self.reg, 'pins_ready', return_value=False), self.assertRaisesRegex(server.Failure, 'recover'):
                        frame_agent.run_script(server, name, args)
                    launch.assert_not_called()
                    frame_agent.run_script(server, name, args)
                    self.assertFalse(opened[0].exists())

    def test_direct_channels_wait_for_key_recovery(self):
        import server
        fd.pin_key(self.id, *KEY.split())
        opts = self.link.first_route(self.reg.get(self.id))
        upload = self.dir / 'test.txt'
        upload.write_bytes(b'upload')
        with mock.patch.multiple(server, LINK=self.link, SSH=['ssh', *opts], FRAME='frame', ensure_master=mock.Mock()), \
                mock.patch.object(self.reg, 'pins_ready', return_value=False), \
                mock.patch.object(server.shutil, 'which', return_value=None), \
                mock.patch.object(subprocess, 'Popen', side_effect=AssertionError('unexpected launch')) as launch:
            for name, start in [('video', lambda: server.Handler.stream_video(None, {})),
                                ('recording', lambda: server._record_channel('test', None)),
                                ('upload', lambda: server.push_file(upload))]:
                with self.subTest(channel=name), self.assertRaisesRegex(server.Failure, 'recover'):
                    start()
            launch.assert_not_called()

    def test_handshake_and_recording_keep_the_selected_key(self):
        import server
        device = self.reg.get(self.id)
        for mode in ('master', 'one-shot', 'recording'):
            with self.subTest(mode=mode):
                # Stage the replacement before mocking SSH. On Windows, pin_key
                # runs whoami and icacls through the same subprocess module.
                fd.pin_key(self.id, *OTHER.split())
                replacement = fd.known_hosts(self.id).rename(self.dir / 'replacement')
                fd.pin_key(self.id, *KEY.split())
                opts = self.link.first_route(device)
                self.link.control = mode == 'master'
                with mock.patch.multiple(server, LINK=self.link, SSH=['ssh', *opts], FRAME='frame', ensure_master=mock.Mock()), \
                        mock.patch.object(self.link, 'check', return_value=False), \
                        mock.patch.object(subprocess, 'Popen') as launch:
                    opened = []

                    def read_key(argv):
                        replacement.replace(fd.known_hosts(self.id))
                        opened.append(self._selected_copy(argv))

                    if mode == 'recording':
                        proc = server._record_channel('test', None)
                        try:
                            read_key(launch.call_args.args[0])  # the child runs after launch returns
                        finally:
                            server.recorder.release(proc)
                    else:
                        def start(argv, **kwargs):
                            read_key(argv)
                            raise OSError('test launch ended')

                        launch.side_effect = start
                        self.assertEqual(self.link.handshake(device, {'host': '192.0.2.1'}, {}, 'deck'), 'stop')
                    self.assertFalse(opened[0].exists())

    def test_cached_commands_wait_for_key_recovery(self):
        import server_ssh
        fd.pin_key(self.id, *KEY.split())
        link = self.link
        link.routed_device = self.reg.get(self.id)
        opts = link.first_route(link.routed_device)
        link.applied = link.connected_route = ('frame', opts)
        link.state.update(phase='connected', status_id='test', via={'host': '192.0.2.1'},
                          route_generation=link.gen, device={'id': self.id})
        link.kicks.clear()
        frozen = ['ssh', *opts, 'frame']
        self.assertIsNotNone(link.status_route(self.id, 'test'))
        with mock.patch.object(server_ssh, 'LINK', link), mock.patch.object(link, 'ensure'), \
                mock.patch.object(server_ssh, 'SSH', frozen[:-1]), mock.patch.object(self.reg, 'pins_ready', return_value=False), \
                mock.patch.object(frame_host, 'run_ssh', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            for route, retry in ((None, False), (None, True), (frozen, False)):
                with self.subTest(route=route, retry=retry), self.assertRaisesRegex(server_ssh.Failure, 'recover'):
                    server_ssh.ssh('true', route=route, retry=retry)
            self.assertIsNone(link.status_route(self.id, 'test'))
            run.assert_not_called()

    def test_a_failed_restore_keeps_the_original_and_stops_using_the_new_key(self):
        fd.pin_key(self.id, *KEY.split())
        self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
        pin = fd.known_hosts(self.id)
        before, replace = pin.read_bytes(), os.replace

        def fail_restore(source, target):
            if target == pin and str(source).endswith('.old'):
                raise PermissionError('Cannot restore')
            return replace(source, target)

        with mock.patch.object(os, 'replace', fail_restore), mock.patch.object(self.reg, '_replace', return_value='Full'), \
                self.assertRaisesRegex(PermissionError, 'Cannot restore'):
            self.trust_other_key()
        self.assertFalse(pin.exists())
        self.assertEqual([p.read_bytes() for p in pin.parent.glob('*.old')], [before])
        self.assertTrue(fd.Registry(self.path, self.config).pins_ready())
        self.assertEqual(pin.read_bytes(), before)
        self.assertEqual(list(pin.parent.iterdir()), [pin])
        self.assertIn('StrictHostKeyChecking=yes', self.link.first_route(self.reg.get(self.id)))

    def test_failed_address_import_removes_only_its_own_key(self):
        before = self.path.read_bytes()
        fs.write_managed_config("frame", "192.0.2.17")
        (self.dir / "known_hosts").touch()
        pin = fd.known_hosts(self.id)
        with mock.patch.object(fd, "_keygen", return_value=mock.Mock(stdout=f"192.0.2.17 {KEY}\n")), \
                mock.patch.object(self.reg, "_replace", return_value="full"):
            self.assertIsNone(self.reg.sync_from_config())
            self.assertEqual(self.path.read_bytes(), before)
            self.assertFalse(pin.exists())
            fd.pin_key(self.id, *OTHER.split())
            saved = pin.read_bytes()
            self.assertIsNone(self.reg.sync_from_config())
            self.assertEqual(pin.read_bytes(), saved)

    def test_address_import_keeps_a_key_saved_during_lookup(self):
        fs.write_managed_config("frame", "192.0.2.17")
        (self.dir / "known_hosts").touch()
        pin = fd.pin_dir() / self.id
        saved = f"# another save\n{fd.host_key_alias(self.id)} {OTHER}\n".encode()

        def lookup(*args):
            pin.write_bytes(saved)
            return mock.Mock(stdout=f"192.0.2.17 {KEY}\n")

        for fails in (True, False):
            with self.subTest(fails=fails), mock.patch.object(fd, "_keygen", lookup), \
                    mock.patch.object(self.reg, "_replace", side_effect=(lambda: "full") if fails else self.reg._replace):
                pin.unlink(missing_ok=True)
                self.assertIs(self.reg.sync_from_config(), None if fails else True)
                self.assertEqual(pin.read_bytes(), saved)
                if not fails:
                    self.assertEqual(self.reg.get(self.id)["identity"], [fd.fingerprint(OTHER.split()[1])])

    def test_an_import_that_fails_is_tried_again(self):
        self.link.watch_config()
        fs.write_managed_config("frame-2", "192.0.2.9")
        with mock.patch.object(os, "replace", side_effect=self.fails_for(self.path)), self.assertRaises(OSError):
            self.link.watch_config()
        self.assertEqual([d["alias"] for d in self.reg.devices()], ["frame"])
        self.link.import_again = 0  # a minute later
        self.link.watch_config()
        self.assertEqual([d["addresses"][0]["host"] for d in self.reg.devices()], ["192.0.2.1", "192.0.2.9"])

    @locked
    def test_what_the_app_learns_isnt_remembered_if_it_cant_be_saved(self):
        self.link.watch_config()
        before = self.reg.snapshot()
        device, self.link.attempt_gen = self.reg.get(self.id), self.link.gen
        with self.unreadable():
            self.reg.record_success(self.id, "192.0.2.1", "n-1", 5)
            self.assertEqual(self.reg.snapshot(), before)
            self.link._learn_config(device, "192.0.2.77")  # the config has the new address, the list doesn't yet
        self.link.watch_config()
        self.assertEqual(self.reg.get(self.id)["config_host"], "192.0.2.77")

    @locked
    def test_an_approved_pairing_waits_for_the_list(self):
        self.link.setup_approval = {"token": "t", "expires": frame_link.now() + 99, "active": self.link.active_device()["id"], "generation": self.link.gen, "config_path": self.config,
                                    "target": {"alias": "frame-2", "host": "192.0.2.9", "port": 22, "user": "steamos"}}
        before = self.config.read_bytes()
        with self.unreadable(), self.assertRaisesRegex(fs.SetupError, "can't be read, so nothing was changed in it"):
            self.link.watch_config()
            fs.activate_pairing("t", self.link, contextlib.nullcontext())
        self.assertEqual(self.config.read_bytes(), before)
        self.link.watch_config()
        self.assertTrue(fs.activate_pairing("t", self.link, contextlib.nullcontext())["ok"])

    def saved_address_key(self, address, key):
        source = self.dir / "known_hosts"
        entry = f"{address} {key}\n"
        source.write_text(entry, encoding="utf-8")

        def lookup(*args):
            if args == ("-F", address, "-f", str(source)):
                return subprocess.CompletedProcess(args, 0, entry)
            return subprocess.CompletedProcess(args, 1, "")

        return mock.patch.object(fd, "_keygen", lookup)

    def test_pairing_stops_when_recovery_fails_once(self):
        fd.pin_key(self.id, *KEY.split())
        original = fd.known_hosts(self.id).read_bytes()
        self.path.write_bytes(b"{")
        reg = fd.Registry()
        link = frame_link.Link(reg, env_alias="frame", mux_base=[], control=None, apply=lambda *_: None, explain=str)
        backup = frame_host.before_saving
        failed = False

        def fail_once(path, problem):
            nonlocal failed
            if path == self.path and problem and not failed:
                failed = True
                raise frame_host.CantReplace("Couldn't save a copy")
            return backup(path, problem)

        with self.saved_address_key("192.0.2.1", OTHER):
            with mock.patch.object(frame_host, "before_saving", side_effect=fail_once):
                link.watch_config()
                self.assertTrue(link.active_device()["recovering"])
                link.setup_approval = {"token": "t", "expires": frame_link.now() + 99, "active": link.active_device()["id"],
                                       "generation": link.gen, "config_path": self.config,
                                       "target": {"alias": "frame", "host": "192.0.2.1", "port": 22, "user": "deck"}}
                failed = False
                with self.assertRaisesRegex(fs.SetupError, "not in your list of headsets"):
                    fs.activate_pairing("t", link, link.work_lock)
                self.assertTrue(failed)
            self.assertTrue(link.active_device()["recovering"])
            self.assertIsNone(reg.by_alias("frame"))
            self.assertEqual(self.path.read_bytes(), b"{")
            retry = fd.Registry()
            self.assertTrue(retry.sync_from_config())
            self.assertEqual(retry.recorded_keys("frame"), [])
            self.assertFalse(fd.pinned(retry.by_alias("frame")["id"]))
            self.assertEqual(fd.known_hosts(self.id).read_bytes(), original)

    def test_recovery_keeps_each_headsets_own_record(self):
        ours = fd.fingerprint(KEY.split()[1])
        self.reg.record_identity(self.id, [ours])
        fd.pin_key("previous", *OTHER.split())
        self.assertEqual(self.reg.recorded_keys("frame"), [ours])

    def test_recovery_with_two_unassigned_headsets_needs_confirmation(self):
        fs.write_managed_config("polar", "192.0.2.2")
        fd.pin_key(self.id, *KEY.split())
        fd.pin_key("previous", *OTHER.split())
        self.path.write_bytes(b"{")
        (self.dir / "known_hosts").write_text(f"192.0.2.1 {OTHER}\n", encoding="utf-8")
        reg = fd.Registry(path=self.path, config=self.config)
        self.assertEqual(reg.recorded_keys("frame"), [])
        reg.sync_from_config()
        self.assertFalse(fd.pinned(reg.by_alias("frame")["id"]))
        self.assertEqual(reg.recorded_keys("frame"), [])

    def test_restoring_the_config_in_stages_still_requires_confirmation(self):
        self.check_staged_restore(first_has_key=True)

    def test_restoring_an_unpinned_headset_first_doesnt_claim_the_only_saved_key(self):
        self.check_staged_restore(first_has_key=False)

    def check_staged_restore(self, first_has_key):
        fc = fs.frame_connect
        first = self.config.read_bytes()
        fs.write_managed_config("polar", "192.0.2.2", port=2222)
        both = self.config.read_bytes()
        self.reg.sync_from_config()
        if first_has_key:
            fd.pin_key(self.id, *KEY.split())
        fd.pin_key(self.reg.by_alias("polar")["id"], *OTHER.split())
        saved = {p: p.read_bytes() for p in fd.pin_dir().iterdir()}
        for damage in ("missing", "damaged", "partial"):
            with self.subTest(damage=damage), mock.patch.multiple(fc, FRAME_ALIAS="polar", CONFIG=self.config), \
                    mock.patch.object(fc, "known_keys", return_value=[tuple(KEY.split())]), \
                    self.saved_address_key("[192.0.2.2]:2222", KEY):
                if damage == "missing":
                    self.path.unlink()
                elif damage == "partial":
                    self.path.write_bytes(b'{"devices":[{"alias":"frame"},{"alias":"polar"}]}')
                else:
                    self.path.write_bytes(b"{")
                self.config.write_bytes(first)
                self.assertTrue(fd.Registry().sync_from_config())
                previous = fd.Registry().by_alias("frame")
                self.config.write_bytes(both)
                reg = fd.Registry()
                self.assertEqual(reg.recorded_keys("polar"), [])
                with self.assertRaisesRegex(ValueError, "Check its key"):
                    fc.paired_headset("192.0.2.2:2222")
                self.assertTrue(reg.sync_from_config())
                reg = fd.Registry()
                self.assertEqual(reg.by_alias("frame"), previous)
                self.assertEqual(reg.recorded_keys("polar"), [])
                with self.assertRaisesRegex(ValueError, "Check its key"):
                    fc.paired_headset("192.0.2.2:2222")
                link = frame_link.Link(reg, env_alias="polar", mux_base=[], control=None, apply=lambda *_: None, explain=str)
                opts = link.first_route(reg.by_alias("polar"))
                self.assertIn("StrictHostKeyChecking=yes", opts)
                with contextlib.ExitStack() as stack, self.assertRaises(frame_link.MissingPin):
                    frame_link.checked_ssh(reg, ["ssh", *opts, "polar"], stack)
                self.assertEqual({p: p.read_bytes() for p in fd.pin_dir().iterdir()}, saved)

    def test_an_older_list_still_checks_the_missing_headset(self):
        first, older = self.config.read_bytes(), self.reg.snapshot()
        fs.write_managed_config("polar", "192.0.2.2", port=2222)
        both = self.config.read_bytes()
        self.reg.sync_from_config()
        missing = self.reg.by_alias("polar")["id"]
        fd.pin_key(missing, *OTHER.split())
        saved = fd.known_hosts(missing).read_bytes()
        fc = fs.frame_connect
        for active in (self.id, missing):
            with self.subTest(active=active), mock.patch.multiple(fc, FRAME_ALIAS="polar", CONFIG=self.config), \
                    mock.patch.object(fc, "known_keys", return_value=[tuple(KEY.split())]), \
                    self.saved_address_key("[192.0.2.2]:2222", KEY):
                self.path.write_text(json.dumps(dict(older, active=active)), encoding="utf-8")
                self.config.write_bytes(first)
                fd.Registry().sync_from_config()
                self.config.write_bytes(both)
                reg = fd.Registry()
                self.assertEqual(reg.recorded_keys("polar"), [fd.fingerprint(OTHER.split()[1])])
                with self.assertRaisesRegex(ValueError, "Check its key"):
                    fc.paired_headset("192.0.2.2:2222")
                self.assertTrue(reg.sync_from_config())
                reg = fd.Registry()
                self.assertEqual(reg.active(), active)
                self.assertEqual(reg.by_alias("frame"), older["devices"][0])
                self.assertEqual(reg.recorded_keys("polar"), [])
                self.assertFalse(fd.pinned(reg.by_alias("polar")["id"]))
                self.assertEqual(fd.known_hosts(missing).read_bytes(), saved)

    def test_confirming_the_last_saved_headset_allows_a_new_one(self):
        first = self.config.read_bytes()
        fs.write_managed_config("polar", "192.0.2.2", port=2222)
        both = self.config.read_bytes()
        self.reg.sync_from_config()
        fd.pin_key(self.id, *KEY.split())
        fd.pin_key(self.reg.by_alias("polar")["id"], *OTHER.split())
        saved = {p: p.read_bytes() for p in fd.pin_dir().iterdir()}
        self.path.unlink()
        self.config.write_bytes(first)
        self.assertTrue(fd.Registry().sync_from_config())
        self.config.write_bytes(both)
        self.assertTrue(fd.Registry().sync_from_config())
        fs.write_managed_config("tundra", "192.0.2.3", port=2222)
        for alias, key in (("frame", KEY), ("polar", OTHER)):
            reg = fd.Registry()
            self.assertEqual(reg.recorded_keys("tundra"), [])
            device = reg.by_alias(alias)
            kind, blob = key.split()
            reg.trust_identity(device["id"], dict(type=kind, blob=blob, fingerprint=fd.fingerprint(blob),
                                                  user=device["user"], port=device["port"], host=device["config_host"]))
        new_key = "ssh-ed25519 Q0ND"
        with self.saved_address_key("[192.0.2.3]:2222", new_key):
            reg = fd.Registry()
            self.assertIsNone(reg.recorded_keys("tundra"))
            self.assertTrue(reg.sync_from_config())
            self.assertEqual(fd.Registry().recorded_keys("tundra"), [fd.fingerprint(new_key.split()[1])])
        self.assertEqual({p: p.read_bytes() for p in saved}, saved)

    def test_a_matching_import_accounts_for_the_saved_key(self):
        fd.pin_key(self.id, *KEY.split())
        self.path.unlink()
        with self.saved_address_key("192.0.2.1", KEY):
            self.assertTrue(fd.Registry().sync_from_config())
            fs.write_managed_config("polar", "192.0.2.2")
            reg = fd.Registry()
            self.assertEqual(reg.recorded_keys("frame"), [fd.fingerprint(KEY.split()[1])])
            self.assertIsNone(reg.recorded_keys("polar"))
            self.assertTrue(reg.sync_from_config())
            self.assertFalse(fd.identity_established(reg.by_alias("polar")))

    def test_a_match_applies_only_to_the_original_saved_record(self):
        fd.pin_key(self.id, *KEY.split())
        self.path.unlink()
        reg = fd.Registry()
        with self.saved_address_key("192.0.2.1", KEY):
            self.assertTrue(reg.sync_from_config())
        kind, blob = OTHER.split()
        reg.trust_identity(reg.by_alias("frame")["id"], dict(type=kind, blob=blob, fingerprint=fd.fingerprint(blob),
                                                           user="deck", port=22, host="192.0.2.1"))
        fs.write_managed_config("polar", "192.0.2.2")
        self.assertIsNone(fd.Registry().recorded_keys("polar"))
        fd.pin_key(self.id, *OTHER.split())
        self.assertEqual(fd.Registry().recorded_keys("polar"), [fd.fingerprint(blob)])
        fd.known_hosts(self.id).write_bytes(b"")
        self.assertEqual(fd.Registry().recorded_keys("polar"), [])

    def test_saving_before_the_missing_block_returns_keeps_the_other_headset(self):
        first = self.config.read_bytes()
        fs.write_managed_config("polar", "192.0.2.2")
        both = self.config.read_bytes()
        self.reg.sync_from_config()
        kept = self.reg.by_alias("frame")
        fd.pin_key(self.id, *KEY.split())
        fd.pin_key(self.reg.by_alias("polar")["id"], *OTHER.split())
        self.path.write_text(json.dumps({"devices": [kept, {"alias": "polar"}]}), encoding="utf-8")
        self.config.write_bytes(first)
        fd.Registry().record_network({"id": "home"})
        self.config.write_bytes(both)
        with self.saved_address_key("192.0.2.2", KEY):
            reg = fd.Registry()
            self.assertEqual(reg.recorded_keys("polar"), [fd.fingerprint(OTHER.split()[1])])
            self.assertTrue(reg.sync_from_config())
            self.assertEqual(reg.by_alias("frame"), kept)
            self.assertEqual(reg.recorded_keys("polar"), [])

    def test_restoring_one_of_two_aliases_doesnt_identify_the_remaining_key(self):
        first = self.config.read_bytes()
        fs.write_managed_config("polar", "192.0.2.2")
        both = self.config.read_bytes()
        fd.pin_key(self.id, *KEY.split())
        self.path.unlink()
        fd.Registry().record_network({"id": "home"})
        self.config.write_bytes(first)
        self.assertTrue(fd.Registry().sync_from_config())
        self.config.write_bytes(both)
        with self.saved_address_key("192.0.2.2", KEY):
            reg = fd.Registry()
            self.assertEqual(reg.recorded_keys("polar"), [])
            self.assertTrue(reg.sync_from_config())
            self.assertFalse(fd.pinned(reg.by_alias("polar")["id"]))

    @locked
    def test_recovery_waits_until_both_sources_can_be_read(self):
        fd.pin_key(self.id, *KEY.split())
        for path in (fd.pin_dir(), self.config):
            with self.subTest(path=path):
                self.path.write_bytes(b"{")
                reg = fd.Registry(path=self.path, config=self.config)
                mode = path.stat().st_mode
                path.chmod(0)
                try:
                    self.assertTrue(reg.may_have_had("frame"))
                    self.assertEqual(reg.recorded_keys("frame"), [])
                    self.assertFalse(fs.frame_connect.new_to_the_app())
                    reg.record_network({"id": "home"})
                    self.assertIsNone(reg.sync_from_config())
                    self.assertEqual(self.path.read_bytes(), b"{")
                finally:
                    path.chmod(mode)
                reg.sync_from_config()
                self.assertTrue(fd.identity_established(reg.by_alias("frame")))

    def test_recovered_headset_still_needs_confirmation_after_a_move(self):
        fd.pin_key(self.id, *KEY.split())
        self.path.write_bytes(b"{")
        reg = fd.Registry(path=self.path, config=self.config)
        reg.sync_from_config()
        device = reg.by_alias("frame")
        self.assertTrue(fd.identity_established(device))
        self.assertFalse(fd.pinned(device["id"]))
        (self.dir / "known_hosts").write_text(f"192.0.2.51 {OTHER}\n", encoding="utf-8")
        fs.write_managed_config("frame", "192.0.2.51")
        reg.sync_from_config()
        self.assertFalse(fd.pinned(device["id"]))

    def trust_other_key(self):
        kind, blob = OTHER.split()
        self.link.scans[self.id] = dict(at=frame_link.now(), fingerprint=fd.fingerprint(blob), type=kind,
                                       blob=blob, port=22, user="deck", host="192.0.2.1", matches=False)
        self.act("identity-trust", fingerprint=fd.fingerprint(blob))

    @unittest.skipIf(os.name == "nt", "uses POSIX record locks")
    def test_key_install_and_rollback_hold_the_registry_lock(self):
        fd.pin_key(self.id, *KEY.split())
        pin, replace, checks = fd.known_hosts(self.id), os.replace, []
        probe = """import fcntl, sys
with open(sys.argv[1], 'a+') as lock:
    try:
        fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('locked')
"""

        def check_lock(source, target):
            if target == pin:
                checks.append(subprocess.check_output([sys.executable, "-I", "-c", probe, str(self.path) + ".lock"],
                                                      text=True, timeout=10).strip())
            return replace(source, target)

        with mock.patch.object(os, "replace", check_lock), mock.patch.object(self.reg, "_replace", return_value="Disk full"), \
                self.assertRaisesRegex(fd.DeviceError, "Disk full"):
            self.trust_other_key()
        self.assertEqual(checks, ["locked", "locked"])

    def test_failed_key_save_keeps_an_edit_during_registry_write(self):
        pin = fd.known_hosts(self.id)
        self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
        for existing, edit in itertools.product((False, True), ("replace", "write", "remove")):
            with self.subTest(existing=existing, edit=edit):
                pin.unlink(missing_ok=True)
                if existing:
                    fd.pin_key(self.id, *KEY.split())
                edited = b"# edited while saving\n"

                def editor():
                    self.assertIn(OTHER.encode(), pin.read_bytes())
                    if edit == "remove":
                        pin.unlink()
                    elif edit == "write":
                        pin.write_bytes(edited)
                    else:
                        tmp = pin.with_suffix(".editor")
                        tmp.write_bytes(edited)
                        tmp.replace(pin)
                    raise PermissionError("can't save Devices")

                with mock.patch.object(self.reg, "_replace", editor), self.assertRaises(PermissionError):
                    self.trust_other_key()
                self.assertEqual(pin.read_bytes() if pin.exists() else None, None if edit == "remove" else edited)

    @locked
    def test_a_failed_key_save_preserves_the_original_file_or_link(self):
        pin = fd.known_hosts(self.id)
        self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
        for link, first in itertools.product((False, True), repeat=2):
            with self.subTest(link=link, first=first):
                fd.pin_key(self.id, *KEY.split())
                pin.chmod(0o400)
                if link:
                    pin.rename(self.dir / "original")
                    pin.symlink_to("../original")
                before = pin.read_bytes(), pin.lstat().st_ino, pin.stat().st_mode
                attempts, replace = [], os.replace

                def install(source, target):
                    if target == pin:
                        attempts.append(source)
                        if first and len(attempts) == 1:
                            raise OSError(errno.ENOSPC, "Disk full")
                    return replace(source, target)

                try:
                    if not first:
                        self.dir.chmod(0o500)
                    with mock.patch.object(os, "replace", install), self.assertRaises(OSError):
                        self.trust_other_key()
                finally:
                    self.dir.chmod(0o700)
                # A read-only registry now prevents even the first swap.
                self.assertEqual(len(attempts), 1 if first else 0)
                self.assertEqual((pin.read_bytes(), pin.lstat().st_ino, pin.stat().st_mode), before)
                self.assertEqual(pin.is_symlink(), link)
                self.assertEqual(list(pin.parent.iterdir()), [pin])

    def test_replacing_a_key_when_space_runs_out(self):
        fd.pin_key(self.id, *KEY.split())
        path = fd.known_hosts(self.id)
        before = path.read_bytes()
        kind, blob = OTHER.split()
        self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
        self.link.scans[self.id] = dict(at=frame_link.now(), fingerprint=fd.fingerprint(blob), type=kind,
                                       blob=blob, port=22, user="deck", host="192.0.2.1", matches=False)
        replace, mkstemp = os.replace, tempfile.mkstemp
        failure = OSError(errno.ENOSPC, "Disk full")

        def save(source, target):
            if target == self.path:
                prepare.side_effect = failure
                raise failure
            return replace(source, target)

        with mock.patch.object(tempfile, "mkstemp", wraps=mkstemp) as prepare, mock.patch.object(os, "replace", save), self.assertRaises(OSError):
            self.act("identity-trust", fingerprint=fd.fingerprint(blob))
        self.assertEqual(self.reg.recorded_keys("frame"), [fd.fingerprint(KEY.split()[1])])
        self.assertEqual(path.read_bytes(), before)

    @locked
    def test_replacing_a_key_requires_a_readable_original(self):
        fd.pin_key(self.id, *KEY.split())
        path = fd.known_hosts(self.id)
        before = path.read_bytes()
        path.chmod(0)
        try:
            with self.assertRaisesRegex(fd.DeviceError, "left unchanged"):
                self.trust_other_key()
        finally:
            path.chmod(0o600)
        self.assertEqual(path.read_bytes(), before)

    def test_opening_the_terminal_keeps_a_dismissed_headset_removed(self):
        self.reg.add_device("polar")
        self.reg.remove_device(self.id)
        self.act("setup", alias="frame")
        self.reg.sync_from_config()
        self.assertIsNone(self.reg.by_alias("frame"))

    def test_after_damage_without_a_lost_key_a_headset_is_new(self):
        """No key is saved, or only one of a headset that's still listed."""
        listed = self.reg.add_device("frame-2")
        for keys in (0, 1):
            with self.subTest(keys=keys):
                if keys:
                    fd.pin_key(listed["id"], *KEY.split())
                self.path.write_text(json.dumps({"version": 1, "devices": [listed, {"alias": "frame", "name": "no id"}]}), encoding="utf-8")
                reg = fd.Registry(path=self.path, config=self.config)
                reg.sync_from_config()
                self.assertFalse(fd.identity_established(reg.by_alias("frame")))

    def test_a_key_of_another_computer_isnt_taken_for_a_lost_one(self):
        """The saved key is gone, its fingerprint is still recorded, and setup has saved a new address."""
        fd.pin_key(self.id, *KEY.split())
        self.reg.record_identity(self.id, [fd.fingerprint(KEY.split()[1])])
        other = KEY.split()[1][:-3] + ("AAA" if KEY[-3:] != "AAA" else "AAB")
        for blob, taken in ((other, False), (KEY.split()[1], True)):
            with self.subTest(taken=taken):
                fd.forget_pin(self.id)
                host = "192.0.2.88" if taken else "192.0.2.87"
                (fd.ssh_dir() / "known_hosts").write_text(f"{host} ssh-ed25519 {blob}\n", encoding="utf-8")
                fs.write_managed_config("frame", host)
                self.reg.sync_from_config()
                self.assertEqual(self.reg.get(self.id)["config_host"], host)
                self.assertEqual(fd.pinned(self.id), taken)
                self.assertTrue(fd.identity_established(self.reg.get(self.id)))

    def test_a_list_that_was_moved_away_is_like_a_damaged_one(self):
        fd.pin_key(self.id, *KEY.split())
        self.path.rename(self.dir / "old.json")
        reg = fd.Registry(path=self.path, config=self.config)
        self.assertTrue(reg.may_have_had("frame"))
        reg.sync_from_config()
        self.assertTrue(fd.identity_established(reg.by_alias("frame")))
        self.assertFalse(fd.pinned(reg.by_alias("frame")["id"]))
        self.assertFalse(reg.may_have_had("frame-9"))

    def test_what_a_missing_list_had_is_remembered_if_something_else_is_saved_first(self):
        fd.pin_key(self.id, *KEY.split())
        self.path.unlink()
        fd.Registry(path=self.path, config=self.config).record_network({"id": "n-1", "name": "home"})
        reg = fd.Registry(path=self.path, config=self.config)
        self.assertTrue(reg.may_have_had("frame"))
        reg.sync_from_config()
        self.assertTrue(fd.identity_established(reg.by_alias("frame")))

    def test_who_may_have_been_in_a_damaged_list(self):
        """Somebody who has never set up a headset isn't kept from it."""
        for text, key, had, had_other in ((b"{", False, True, False), (b"{", True, True, True), (b'{"devices": [{"alias": "x"}]}', False, True, False), (None, False, False, False), (None, True, True, False)):
            with self.subTest(text=text, key=key):
                self.path.unlink(missing_ok=True) if text is None else self.path.write_bytes(text)
                fd.pin_key(self.id, *KEY.split()) if key else fd.forget_pin(self.id)
                reg = fd.Registry(path=self.path, config=self.config)
                self.assertEqual((reg.may_have_had("frame"), reg.may_have_had("frame-9")), (had, had_other))

    def test_after_damage_a_headset_isnt_trusted_like_a_new_one(self):
        """Its key is still there, under an id that only the damaged list knew."""
        fd.pin_key(self.id, *KEY.split())
        for first in ("the import", "something else"):
            with self.subTest(first):
                self.path.write_bytes(b"{")
                reg = fd.Registry(path=self.path, config=self.config)
                if first == "something else":
                    reg.record_network({"id": "n-1", "name": "home"})
                reg.sync_from_config()
                device = reg.by_alias("frame")
                self.assertNotEqual(device["id"], self.id)
                self.assertTrue(fd.identity_established(device))
                self.assertFalse(fd.pinned(device["id"]))
        # The page says that it was damaged until the user has changed something since.
        link = frame_link.Link(reg, env_alias=None, mux_base=[], control=None, apply=lambda *_: None, explain=str)
        self.assertIn(frame_link.devices_view(link)["damagedCopy"], [p.name for p in self.dir.iterdir()])
        reg.update_device(device["id"], name="Mine")
        self.assertIsNone(frame_link.devices_view(link)["damagedCopy"])
        # Confirming the original key lets the next headset pair for the first time.
        kind, blob = KEY.split()
        reg.trust_identity(device["id"], dict(type=kind, blob=blob, fingerprint=fd.fingerprint(blob),
                                              user="deck", port=22, host="192.0.2.1"))
        fs.write_managed_config("frame-7", "192.0.2.77")
        reg.sync_from_config()
        self.assertFalse(fd.identity_established(reg.by_alias("frame-7")))

    def test_pairing_that_cant_be_saved_says_so(self):
        """The list stops being readable, or can't be written, after the headset has approved."""
        pair = {"link": self.link, "ssh_dir": self.dir, "alias": "frame-2", "verify_ssh": False}
        with mock.patch.multiple(fs.frame_connect, fetch_login=mock.Mock(return_value="steamos"), register=mock.Mock(return_value=(True, "Registered"))), \
                mock.patch.object(fs, "ensure_keys", return_value={"devkit_pub": "ssh-rsa fixture", "comment": "fixture"}):
            before = self.config.read_bytes()
            with mock.patch.object(self.reg, "cant_change", side_effect=[None, "Your list can't be read"]), self.assertRaisesRegex(fs.SetupError, "approved access. Your list can't be read"):
                fs.pair_devkit("192.0.2.9", **pair)
            self.assertEqual(self.config.read_bytes(), before)
            with mock.patch.object(os, "replace", side_effect=self.fails_for(self.path)), self.assertRaisesRegex(fs.SetupError, "saved in ~/.ssh/config, but not in your list of headsets"):
                fs.pair_devkit("192.0.2.9", **pair)

    def test_a_damaged_list_is_kept(self):
        for damage in DAMAGE + (b'{"devices": 1}',):
            with self.subTest(damage[:9]):
                self.path.write_bytes(damage)
                reg = fd.Registry(path=self.path, config=self.dir / "none")
                self.assertEqual((reg.devices(), reg.problem, self.path.read_bytes()), ([], "it's damaged", damage))
                reg.add_device("frame-2")
                self.assertEqual([d["alias"] for d in fd.Registry(path=self.path, config=self.dir / "none").devices()], ["frame-2"])
                self.assertIn(damage, self.kept())
        self.assertEqual(len(self.kept()), len(DAMAGE) + 1)

    def test_entries_it_cant_use_are_kept_too(self):
        """One from a newer version, say, that names things in another way."""
        good = json.loads(self.path.read_text(encoding="utf-8"))["devices"][0]
        extra = {**good, "id": "x-1", "alias": "frame-9"}
        for entry, more in (({"alias": "frame-9", "name": "Mine"}, {}), ({**extra, "addresses": [{"host": "192.0.2.9", "kind": "satellite"}]}, {}), ({**extra, "addresses": {"home": "192.0.2.9"}}, {}),
                            ({**extra, "port": "2222"}, {}), (extra, {"networks": ["home"]}), (extra, {"networks": {"n-0": "home"}}), (extra, {"dismissed": ["frame-3"]})):
            text = json.dumps({"version": 2, "devices": [good, entry], **more}).encode()
            self.path.write_bytes(text)
            reg = fd.Registry(path=self.path, config=self.config)
            reg.record_network({"id": "n-1", "name": "home"})
            self.assertIn(text, self.kept())
            count = len(self.kept())
            reg.record_network({"id": "n-2", "name": "work"})  # once is enough
            self.assertEqual(len(self.kept()), count)

    def test_another_programs_change_at_the_last_moment_stays(self):
        real = Path.write_text
        changes = {"asked": lambda: self.reg.update_device(self.id, name="Mine"), "by itself": lambda: self.reg.record_network({"id": "n-1", "name": "home"})}
        for start in (self.path.read_bytes(), b'{"devices":['):
            for what, change in changes.items():
                with self.subTest(what, start=start[:12]):
                    self.path.write_bytes(start)
                    editor = json.dumps({"version": 1, "devices": [{**self.reg_entry(), "name": "Editor"}]})

                    def write_text(path, *args, editor=editor, **kwargs):  # ours is written, and not in place yet
                        done = real(path, *args, **kwargs)
                        if path.name == "devices.json.tmp":
                            real(self.path, editor, encoding="utf-8")
                        return done
                    with mock.patch.object(Path, "write_text", write_text):
                        if what == "asked" and start[:12] != b'{"devices":[':
                            with self.assertRaisesRegex(fd.DeviceError, "Another program has just changed"):
                                change()
                        else:
                            with contextlib.suppress(fd.DeviceError):
                                change()
                    self.assertEqual(self.path.read_text(encoding="utf-8"), editor)
                    self.assertEqual([d["name"] for d in self.reg.devices()], ["Editor"])

    def reg_entry(self):
        return {"id": self.id, "alias": "frame", "addresses": [], "user": "deck", "port": 22}

    def test_a_saved_key_is_never_replaced_by_itself(self):
        name = fd.host_key_alias(self.id)
        (self.dir / "known_hosts").write_text(f"192.0.2.43 {OTHER}\n", encoding="utf-8")
        pin, plain = fd.known_hosts(self.id), f"{name} {KEY}\n".encode()
        for what, content, usable in (("a comment in Latin-1", b"# caf\xe9\n" + plain, True), ("not a key", b"something else\n", False), ("can't be read at first", plain, None)):
            with self.subTest(what):
                pin.parent.mkdir(exist_ok=True)
                pin.write_bytes(content)
                real, reads = Path.read_bytes, []

                def read_bytes(path, real=real, reads=reads, usable=usable):
                    if path == pin and usable is None and not reads:
                        reads.append(path)
                        raise PermissionError(13, "Permission denied")
                    return real(path)
                with mock.patch.object(Path, "read_bytes", read_bytes):
                    seeded = fd.seed_pin(self.id, ["192.0.2.43"])
                self.assertEqual((pin.read_bytes(), seeded, fd.pinned(self.id)), (content, usable is True, usable is not False))
        pin.unlink()
        self.assertTrue(fd.seed_pin(self.id, ["192.0.2.43"]))  # with none, it's as before
        if os.name != "nt":
            pin.unlink()
            pin.symlink_to(self.dir / "not mounted")
            self.assertFalse(fd.seed_pin(self.id, ["192.0.2.43"]))
            self.assertTrue(pin.is_symlink())

    @locked
    def test_trusting_a_key_says_so_if_the_list_cant_be_read(self):
        kind, blob = KEY.split()
        scan = {"at": frame_link.now(), "fingerprint": fd.fingerprint(blob), "type": kind, "blob": blob, "port": 22, "user": "deck", "host": "192.0.2.1", "matches": False}
        self.link.scans[self.id] = dict(scan)
        with self.unreadable(), self.assertRaisesRegex(fd.DeviceError, "can't be read, so nothing was changed in it"):
            self.act("identity-trust", fingerprint=scan["fingerprint"])
        self.assertFalse(fd.known_hosts(self.id).exists())
        self.link.scans[self.id] = dict(scan)
        for old in (None, b"# caf\xe9\n" + f"{fd.host_key_alias(self.id)} {OTHER}\n".encode()):  # a failure leaves the key as it was
            if old:
                fd.known_hosts(self.id).write_bytes(old)
            for path in (self.path, fd.known_hosts(self.id)):
                self.link.scans[self.id] = dict(scan)
                before = self.path.read_bytes()
                failure = (mock.patch.object(fd, "_install_new_pin", side_effect=OSError(errno.ENOSPC, "Disk full"))
                           if not old and path != self.path else mock.patch.object(os, "replace", side_effect=self.fails_for(path)))
                with failure, self.assertRaises(OSError):
                    self.act("identity-trust", fingerprint=scan["fingerprint"])
                self.assertEqual((fd.known_hosts(self.id).read_bytes() if old else fd.known_hosts(self.id).exists(), self.path.read_bytes()), (old or False, before))
        self.link.scans[self.id] = dict(scan)
        self.act("identity-trust", fingerprint=scan["fingerprint"])
        self.assertEqual(fd.Registry(path=self.path, config=self.config).get(self.id)["identity"], [scan["fingerprint"]])


if __name__ == "__main__":
    unittest.main()
