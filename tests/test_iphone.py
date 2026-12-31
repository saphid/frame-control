"""iPhone notifications in the headset: frame_iphone.py, the vendored Bluetooth helper, and /api/iphone.

Run: python3 -m unittest discover -s tests -p test_iphone.py
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_iphone as iphone  # noqa: E402
import frame_phone as phone  # noqa: E402

VENDOR = iphone.HELPER.parent
PROMPT = "a" * 32
SAM = {"session": "fixture", "type": "notification", "id": "ancs-1", "app": "Messages", "app_id": "com.apple.MobileSMS",
       "title": "Sam", "message": "See you at 6", "toast": "true"}


def has_dbus():
    code = "import dbus, dbus.mainloop.glib, gi.repository.GLib"
    return bool(shutil.which("dbus-daemon")) and not subprocess.run([sys.executable, "-c", code],
                                                                    capture_output=True).returncode


class Vendored(unittest.TestCase):
    def test_helper_matches_the_documented_local_pins(self):
        pins = dict(re.findall(r"\| (ancs_\w+\.py) \| ([0-9a-f]{64}) \|", (VENDOR / "README.md").read_text("utf-8")))
        self.assertEqual(sorted(pins), sorted(p.name for p in VENDOR.glob("*.py")))
        for name, digest in pins.items():
            self.assertEqual(hashlib.sha256((VENDOR / name).read_bytes()).hexdigest(), digest, name)
        self.assertEqual(hashlib.sha256((VENDOR / "LICENSE.txt").read_bytes()).hexdigest(),
                         "971df854eed4f5dfe8d98329c41cb45cd89ee9e00c614ba8e70cdba8d5a0e4e7")


class Requests(unittest.TestCase):
    def test_validation(self):
        self.assertEqual(iphone.validate({"action": "confirm", "prompt": PROMPT, "code": "048213", "x": 1}),
                         {"action": "confirm", "prompt": PROMPT, "code": "048213"})
        for bad in (None, {}, {"action": "quit"}, {"action": "enable"}, {"action": "options", "privacy": "all"},
                    {"action": "confirm"}, {"action": "confirm", "prompt": PROMPT, "code": "12345"}, {"action": "removeold"},
                    {"action": "removeold", "address": "AA:BB"}):
            with self.subTest(body=bad), self.assertRaises(ValueError):
                iphone.validate(bad)

    def test_messages(self):
        call = {**SAM, "app": "Phone", "app_id": iphone.CALLS, "message": "Incoming Call"}
        for event, privacy, expected in (
                (SAM, "full", (False, "Messages: Sam — See you at 6")),
                (SAM, "app", (False, "Notification from Messages")),
                (call, "full", (True, "Phone: Sam — Incoming Call")),
                (call, "app", (True, "Notification from Phone")),
                # what the helper sends when the iPhone gives no title, or no text
                ({**SAM, "title": "Messages"}, "full", (False, "Messages: See you at 6")),
                ({**SAM, "message": "Sam"}, "full", (False, "Messages: Sam")),
                ({"type": "notification"}, "full", (False, "iPhone"))):
            with self.subTest(event=event, privacy=privacy):
                self.assertEqual(iphone.message(event, privacy), expected)


@unittest.skipIf(sys.platform == "win32", "the worker runs on the Frame (Linux)")
class OnTheFrame(unittest.TestCase):
    """The worker and CLI with a temp home, a fake vrcmd and a fake or real helper."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="fi"))  # short: a Unix socket's path is limited
        self.addCleanup(shutil.rmtree, self.dir)
        self.home, self.got = self.dir / "home", self.dir / "commands.log"
        self.messages = []
        for module, name, value in (
                (phone, "CONFIG", self.home / ".config/frame-control/phone.json"),
                (iphone, "CONFIG", self.home / ".config/frame-control/iphone.json"),
                (iphone, "STATE", self.home / ".local/state/frame-control/iphone"),
                (iphone, "RESTART", 0.2), (iphone, "runtime_dir", lambda: self.dir)):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def helper(self, *states, then="for line in sys.stdin:\n    log.write(line)\n    log.flush()\n"):
        """A stand-in for the vendored helper: says these states, then keeps what it's told."""
        path = self.dir / "helper.py"
        path.write_text(f"import json, sys\nlog = open({str(self.got)!r}, 'a')\nlog.write('start\\n')\nlog.flush()\n"
                        + "".join(f"print({json.dumps({'event': 'state', **s})!r}, flush=True)\n" for s in states) + then)
        return [sys.executable, str(path)]

    @contextlib.contextmanager
    def worker(self, command):
        phone.write_json(iphone.CONFIG, {"enabled": True})
        phone.write_json(phone.CONFIG, {"enabled": False, "privacy": "full", "privacyRevision": "a" * 32})

        def display(text):
            self.messages.append(text)
            return mock.Mock(returncode=0, poll=lambda: 0, communicate=lambda: ("succeeded", None))

        thread = threading.Thread(target=iphone.watch, args=(command, display))
        with mock.patch.object(iphone, "spawn_worker"):
            thread.start()
            try:
                yield
            finally:
                phone.write_json(iphone.CONFIG, {"enabled": False})
                thread.join(15)
        self.assertFalse(thread.is_alive())

    def shown(self):
        return self.messages

    def commands(self):
        return self.got.read_text("utf-8").splitlines() if self.got.exists() else []

    def wait_for(self, check, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            if check():
                return
            time.sleep(0.05)
        self.fail("timed out")

    def wait_state(self, state):
        self.wait_for(lambda: iphone.status()["state"] == state)

    def post(self, event):
        with iphone.socket.socket(iphone.socket.AF_UNIX) as s:
            s.connect(str(self.dir / "frame-control-iphone/frame-notify.sock"))
            s.sendall(json.dumps(event).encode() + b"\n")

    def test_off_starts_nothing(self):
        with mock.patch.object(iphone, "spawn_worker") as spawn:
            self.assertEqual(iphone.command({"action": "status"}),
                             {"enabled": False, "privacy": "app", "state": "off", "error": None})
            spawn.assert_not_called()
            with self.assertRaisesRegex(ValueError, "Turn on"):
                iphone.command({"action": "start_pairing", "action_id": PROMPT})
            on = iphone.command({"action": "enable", "privacy": "full"})
            spawn.assert_called_once()
        self.assertEqual((on["enabled"], on["privacy"], on["state"]), (True, "app", "starting"))
        self.assertEqual(phone.read_config(), {"enabled": False, "privacy": "app",
                                               "privacyRevision": on["privacyRevision"]}, "Android stays off")

    def test_only_the_shown_code_is_confirmed(self):
        with self.worker(self.helper({"state": "pair_confirm", "prompt": PROMPT, "phone": "Sam's iPhone", "code": "048213"})):
            self.wait_state("pair_confirm")
            self.wait_for(lambda: self.shown())
            with self.assertRaisesRegex(RuntimeError, "code changed"):
                iphone.command({"action": "confirm", "prompt": PROMPT, "code": "111111"})
            out = iphone.command({"action": "confirm", "prompt": PROMPT, "code": "048213"})
            self.assertEqual((out["code"], out["phone"]), ("048213", "Sam's iPhone"))
        self.assertEqual([json.loads(line) for line in self.commands()[1:]],
                         [{"command": "confirm", "prompt": PROMPT, "code": "048213"}])
        self.assertIn("048213", self.shown()[0])

    def test_old_phones_are_listed_and_removed_by_address(self):
        ids = {"attempt": "1" * 32, "list_id": "2" * 32}
        with self.worker(self.helper({"state": "pair_conflict", "count": "1", "name1": "Old",
                                     "address1": "AA:BB:CC:DD:EE:FF", **ids})):
            self.wait_state("pair_conflict")
            self.assertEqual(iphone.status()["old"], [{"name": "Old", "address": "AA:BB:CC:DD:EE:FF"}])
            iphone.command({"action": "remove_listed", "address": "AA:BB:CC:DD:EE:FF", **ids})
        self.assertEqual([json.loads(line) for line in self.commands()[1:]],
                         [{"command": "remove_listed", "address": "AA:BB:CC:DD:EE:FF", **ids}])

    def test_privacy_applies_to_the_next_message(self):
        with self.worker(self.helper({"state": "connected", "session": "fixture", "phone": "Sam's iPhone"})):
            self.wait_state("connected")
            self.post(SAM)
            self.wait_for(lambda: iphone.status()["shown"] == 1)
            iphone.command({"action": "options", "privacy": "app"})
            self.post({**SAM, "id": "ancs-2"})
            self.wait_for(lambda: iphone.status()["shown"] == 2)
        self.assertEqual(self.shown(), ["Messages: Sam — See you at 6", "Notification from Messages"])

    def test_a_helper_that_stops_is_started_again(self):
        with self.worker(self.helper({"state": "unpaired"}, then="")):
            self.wait_for(lambda: self.commands().count("start") >= 2)
            self.wait_for(lambda: iphone.status()["error"])

    def test_a_missing_helper_library_is_reported(self):
        with self.worker(self.helper(then="print(json.dumps({'event': 'fatal', 'message': 'no dbus'}), flush=True)\n")):
            self.wait_for(lambda: "couldn't start" in (iphone.status()["error"] or ""))

    def test_frame_notify_keeps_the_iphone_to_itself(self):
        s = iphone.listen(self.dir / "frame-notify.sock")
        self.addCleanup(s.close)
        with self.assertRaisesRegex(RuntimeError, "Frame Notify is running"):
            iphone.command({"action": "enable", "privacy": "full"})
        self.assertFalse(iphone.read_config()["enabled"])
        with self.worker(self.helper({"state": "unpaired"})):
            self.wait_for(lambda: iphone.status()["error"] == iphone.OTHER_APP)
        self.assertEqual(self.commands(), [])

    @unittest.skipUnless(has_dbus(), "needs dbus-daemon, dbus-python and PyGObject")
    def test_pairs_and_shows_notifications_through_the_real_helper(self):
        """The vendored helper against tests/bluez_sim.py: pairing, connecting, ANCS and forgetting."""
        daemon = subprocess.Popen(["dbus-daemon", "--session", "--nofork", "--print-address"], stdout=subprocess.PIPE, text=True)
        self.addCleanup(daemon.stdout.close)
        self.addCleanup(daemon.wait)
        self.addCleanup(daemon.kill)
        env = {"DBUS_SYSTEM_BUS_ADDRESS": daemon.stdout.readline().strip()}
        bluez = subprocess.Popen([sys.executable, str(ROOT / "tests/bluez_sim.py")], env={**os.environ, **env}, text=True,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(bluez.stdout.close)
        self.addCleanup(bluez.wait)
        self.addCleanup(bluez.kill)
        self.addCleanup(bluez.stdin.close)
        self.assertEqual(bluez.stdout.readline(), "ready\n")
        said = []
        reader = threading.Thread(target=lambda: said.extend(json.loads(line) for line in bluez.stdout), daemon=True)
        reader.start()

        def notify(**n):
            bluez.stdin.write(json.dumps({"app_id": "com.apple.MobileSMS", "app": "Messages", **n}) + "\n")
            bluez.stdin.flush()

        with mock.patch.dict(os.environ, env), self.worker(None):
            self.wait_state("unpaired")
            iphone.command({"action": "start_pairing", "action_id": iphone.status()["start_pairing_id"]})
            self.wait_state("pair_confirm")
            self.assertIn({"set": "Pairable", "to": 1}, said)
            self.assertEqual(iphone.status()["code"], "048213")
            self.wait_for(lambda: iphone.status()["shown"] == 1)  # the code
            iphone.command({"action": "confirm", "prompt": iphone.status()["prompt"], "code": "048213"})
            self.wait_state("pair_done")
            self.assertEqual(iphone.status()["ancs"], "yes")
            self.wait_for(lambda: {"listening": True} in said)
            notify(uid=10, title="EARLY_TITLE", message="EARLY_BODY")
            self.wait_for(lambda: iphone.status()["shown"] == 2)
            self.assertEqual(iphone.status()["state"], "pair_done")
            self.assertEqual(self.shown()[1:], ["Messages: EARLY_TITLE — EARLY_BODY"])
            iphone.command({"action": "dismiss"})
            self.wait_state("connected")
            self.assertEqual(said[-2:] if {"listening": True} not in said[-2:] else said[-3:-1],
                             [{"set": "Pairable", "to": 0}, {"set": "PairableTimeout", "to": 0}])
            notify(uid=1, title="Mum", message="Old news", flags=4)  # already on the iPhone
            notify(uid=11, title="EARLY_TITLE", message="EARLY_BODY")  # same attributes, new connection-local ID
            notify(uid=2, title="Sam", message="See you at 6")
            self.wait_for(lambda: iphone.status()["shown"] == 3)
            iphone.command({"action": "forget", "address": iphone.status()["address"]})
            self.wait_state("unpaired")
            self.assertTrue(any("removed" in s for s in said))
        self.assertEqual(self.shown()[1:], ["Messages: EARLY_TITLE — EARLY_BODY", "Messages: Sam — See you at 6"])
        for path in self.home.rglob("*"):
            if path.is_file():
                self.assertNotRegex(path.read_text(errors="replace"), "See you|Sam|Old news|EARLY_TITLE|EARLY_BODY", path)


class Server(unittest.TestCase):
    """/api/iphone checks requests and runs frame_iphone.py on the headset through the helper bundle."""

    @classmethod
    def setUpClass(cls):
        import server
        cls.server = server

    def test_bad_requests_are_400_and_nothing_runs(self):
        with mock.patch.object(self.server, "ssh") as ssh, self.assertRaises(self.server.Failure) as caught:
            self.server.iphone({"action": "confirm", "prompt": PROMPT, "code": "$(reboot)"})
        self.assertEqual(caught.exception.status, 400)
        ssh.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "runs the helper bundle under a temp home")
    def test_the_whole_bundle_reaches_the_headset_and_runs(self):
        self.assertIn(("/api/iphone", "status"), self.server.POLLS)
        self.assertIs(self.server.POST["/api/iphone"], self.server.iphone)
        with tempfile.TemporaryDirectory() as home:
            def ssh(remote, *, stdin, timeout, retry=False):
                return subprocess.run([sys.executable, "-"], input=stdin, capture_output=True, text=True, check=True,
                                      env={**os.environ, "HOME": home}).stdout
            with mock.patch.object(self.server, "ssh", side_effect=ssh):
                self.assertEqual(self.server.iphone({"action": "status"})["state"], "off")
                copy, = (Path(home) / ".cache/frame-control/iphone").iterdir()
                vendor = copy / VENDOR.relative_to(ROOT / "ui")
                self.assertEqual({p.name for p in vendor.iterdir()},
                                 {"ancs_bridge.py", "ancs_service.py", "ancs_protocol.py", "LICENSE.txt"})
                self.assertEqual((vendor / "LICENSE.txt").read_bytes(), (VENDOR / "LICENSE.txt").read_bytes())
                with self.assertRaises(self.server.Failure) as caught:
                    self.server.iphone({"action": "start_pairing", "action_id": PROMPT})
            self.assertEqual(caught.exception.status, 409)


if __name__ == "__main__":
    unittest.main()
