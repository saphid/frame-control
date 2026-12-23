"""Decky, the VR panel and Optional VR software after a headset switch: what the server answers, and the page (tools_follow_headset.cjs)."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import http.client
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import unittest
from unittest import mock

from headset_pair import HeadsetPair
import server  # noqa: E402  (headset_pair adds ui/ to the path)

ROOT = Path(__file__).resolve().parents[1]
READS = ("/api/decky", "/api/headset", "/api/vr/utilities", "/api/status", "/api/running", "/api/steam/owned",
         "/api/computer/state", "/api/android/displays")


class ReadsAcrossASwitch(HeadsetPair):
    """A tool acts on what it last read, so a read that names a headset is answered by that one or not at all."""

    def setUp(self):
        super().setUp()
        self.during = lambda: None

        def answer(*args, **kwargs):
            before = self.link.active_device()["id"]
            self.during()
            return {"from": before, "utilities": []}
        waited = []  # reading() leaves the connection to the read itself
        self.addCleanup(lambda: self.assertEqual(waited, []))
        for target, name, value in ((server.frame_decky, "status", answer), (server.frame_headset, "status", answer),
                                    (server, "steam_frame", answer), (server, "status", answer), (server, "running_games", answer),
                                    (server, "android_displays", answer),
                                    (server, "ssh", lambda *args, **kwargs: json.dumps(answer())),  # /api/computer/state
                                    (server, "ensure_master", lambda: waited.append(1)),
                                    (self.link, "attempt", lambda device: True), (self.link, "close_master", lambda: None)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def get(self, path, device=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", path, headers={"X-Frame-UI": server.UI_KEY, **({"X-Frame-Device": device} if device else {})})
        reply = conn.getresponse()
        body = json.loads(reply.read())
        conn.close()
        return reply.status, body

    def test_a_refused_switch_names_the_running_job_which_can_be_stopped(self):
        with server._jobs_lock:
            server._new_job_locked("Install another", queued=True)
        job = server.start_job("Test org.example.player", lambda cancel: cancel.wait(60) or {}, cancellable=True)["job"]
        status, reply = self.switch(self.b)
        self.assertEqual(status, 400, reply)
        self.assertRegex(reply["error"], r"^Wait for what's running on .* to finish \(Test org\.example\.player\), then try again$")
        self.assertEqual(self.post("/api/job/cancel", {"job": job})[0], 200)
        for _ in range(200):
            if self.switch(self.b)[0] == 200:
                break
            time.sleep(0.05)
        self.assertEqual(self.link.active_device()["id"], self.b)
        self.assertTrue(server._jobs[job]["cancelled"])

    def test_the_headset_it_names_answers(self):
        for path in READS:
            with self.subTest(path=path):
                self.assertEqual(self.get(path, self.a)[0], 200)
                self.assertEqual(self.get(path)[0], 200)  # callers that name none, as before
                self.assertEqual(self.get(path, self.b)[0], 409)

    def test_so_does_the_list_of_titles(self):  # it counts as work, so a switch can't cross it
        with mock.patch.object(server, "ensure_master"), mock.patch.object(server, "backfill_art"), \
                mock.patch.object(server.frame_titles, "list_titles", return_value=[]):
            self.assertEqual([self.get("/api/titles", device)[0] for device in (self.a, None, self.b)], [200, 200, 409])

    def test_a_switch_while_it_is_read_refuses_the_answer(self):
        def there_and_back():
            self.assertEqual([self.switch(d)[0] for d in (self.b, self.a)], [200, 200])
        for path in READS:
            for title, during in (("to the other one", lambda: self.switch(self.b)), ("there and back", there_and_back)):
                with self.subTest(title, path=path):
                    self.assertEqual(self.switch(self.a)[0], 200)
                    self.during = during
                    self.assertEqual(self.get(path, self.a)[0], 409)

    def test_a_reconnect_to_the_same_headset_keeps_the_answer(self):
        def reconnect():  # what the connector does when the network changes, or for the read itself
            before = self.link.snapshot()
            self.link.connect(["network"])
            after = self.link.snapshot()
            self.assertEqual((after["phase"], after["attempt"], after["route_generation"]),
                             ("connected", before["attempt"] + 1, self.link.gen))
        self.during = reconnect
        for path in READS:
            with self.subTest(path=path):
                self.assertEqual(self.get(path, self.a)[0], 200)

    def test_privacy_choices_and_the_contact_email_belong_to_no_headset(self):
        self.assertEqual(self.switch(self.b)[0], 200)
        work = []
        for path in ("/api/telemetry", "/api/telemetry/event", "/api/contact"):
            with self.subTest(path), mock.patch.dict(server.POST, {path: lambda body: work.append(server._work[0]) or {"got": body}}):
                self.assertEqual(self.post(path, {"usage": False}, self.a), (200, {"got": {"usage": False}}))
        self.assertEqual(work, [0, 0, 0])  # and a switch doesn't wait for them
        for path in ("/api/telemetry", "/api/contact"):
            self.assertEqual(self.get(path, self.a)[0], 200)

    def test_what_changes_only_this_computer_belongs_to_no_headset(self):
        page = (ROOT / "ui/index.html").read_text(encoding="utf-8")
        both = json.loads(re.search(r"const COMPUTER_ACTIONS = (\{.*?\n\});", page, re.S)[1])
        self.assertEqual(both, {path: list(actions) for path, actions in server.server_ssh.COMPUTER_ACTIONS.items()})
        self.assertEqual(self.switch(self.b)[0], 200)
        work = []
        own = [(path, action) for path, actions in both.items() for action in actions]
        own += [(path, None) for path in ("/api/settings/artwork", "/api/voice", "/api/report", "/api/webinstall/cancel", "/api/steam-pipewire",
                                       "/api/steam/reports")]
        # Every path that's never the headset's: one too many here lets an install run across a switch.
        self.assertEqual({path for path in server.POST if not server.headset_work(path, {})},
                         {"/api/" + name for name in ("contact contact/prompt devices job/cancel queue report settings/artwork setup/discover setup/pair-devkit"
                                                      " steam-pipewire steam/reports telemetry telemetry/event voice webinstall/cancel").split()})
        others = [("/api/android/backup", "install"), ("/api/autosync", "now"), ("/api/autosync", "resume"), ("/api/backup", "desktop-revert"), ("/api/backup", "restore"), ("/api/macview", "enable"), ("/api/macview", "show"), ("/api/meta", "install"),
                  ("/api/meta", "test"), ("/api/nxnative", "install"), ("/api/quest", "import"), ("/api/record", "start"), ("/api/sources", "game-data"),
                  ("/api/sources/install", None), ("/api/report/preview", None), ("/api/autosync", None), ("/api/autosync", ["settings"])]
        for path, action in own + others:
            with self.subTest(path=path, action=action), \
                    mock.patch.dict(server.POST, {path: lambda body: work.append(server._work[0]) or {"got": 1}}):
                self.assertEqual(self.post(path, {"action": action}, self.a)[0], 200 if (path, action) in own else 409)
        self.assertEqual(work, [0] * len(own))  # and a switch doesn't wait for them

    def test_a_slow_read_never_holds_up_a_switch(self):
        reading, go_on, taken = threading.Event(), threading.Event(), []

        def slow():
            reading.set()
            self.assertTrue(go_on.wait(20))
        self.addCleanup(go_on.set)
        self.during = slow
        take = threading.Thread(target=lambda: taken.append(self.get("/api/decky", self.a)[0]))
        take.start()
        self.assertTrue(reading.wait(20))
        self.assertEqual(self.switch(self.b)[0], 200)
        go_on.set()
        take.join(20)
        self.assertEqual(taken, [409])


@unittest.skipUnless(shutil.which("node"), "Node runs the shared page code")
class ToolsFollowHeadset(unittest.TestCase):
    def test_page(self):
        run = subprocess.run(["node", "--test", str(ROOT / "tests/tools_follow_headset.cjs")],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
