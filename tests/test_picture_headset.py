"""Pictures of a headset's screen only come from the headset the page is showing, and don't hold up a switch: the real
server and headset list, over real HTTP. Only the commands that would reach a headset are replaced."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import server  # noqa: E402
from headset_pair import HeadsetPair  # noqa: E402

SHOT = "20261222101500_1.jpg"
HEADSET_VIEW = "/api/screenshot?view=headset"
PICTURES = {"/api/screenshot": "gamescope", "/api/screenshot?view=panel&window=1&display=:0": "panel",
            f"/api/shots/image?id=1/620/{SHOT}": None, f"/api/shots/image?id=1/620/{SHOT}&thumb=1": None}
# What a picture is chosen from: window numbers, and the names of Steam's shots.
LISTS = {"/api/panels": b'{"panels": []}', "/api/shots": f"1/760/remote/620/screenshots/{SHOT}\t5\t1766400000\n".encode()}
STREAM = "/api/stream?h=720&fps=30"
READS = (*PICTURES, *LISTS, STREAM)  # all but the headset view, which counts as work


class Video:
    """An ffmpeg that has already exited, leaving its video to read."""
    def __init__(self, stdout):
        self.stdin, self.stdout = io.BytesIO(), stdout

    def poll(self):
        return 0


class Door:
    """The lock a switch and the check of a picture's headset both need. Tells when somebody comes to it, and whether
    they have to wait there."""
    def __init__(self, lock):
        self.lock, self.watching, self.reached, self.waits = lock, False, threading.Event(), False

    def __enter__(self):
        if self.watching and not self.reached.is_set():
            self.waits = self.lock.locked()
            self.reached.set()
        self.lock.acquire()

    def __exit__(self, *_):
        self.lock.release()


class PicturesAcrossASwitch(HeadsetPair):
    def setUp(self):
        super().setUp()
        self.reply, self.connections = None, []
        # Use a saved identity for each managed route, including the video channel.
        pins = mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": str(self.link.reg.path.parent)})
        pins.start()
        self.addCleanup(pins.stop)
        with mock.patch.object(server.frame_host, "make_private"):
            for device, blob in ((self.a, "QUFBQQ=="), (self.b, "QkJCQg==")):
                server.frame_devices.pin_key(device, "ssh-ed25519", blob)
        # The connector's own routing. Only its thread is missing, so nothing here opens a connection.
        self.addCleanup(server.route, server.FRAME, list(server.HOST_OPTS))
        self.link._apply, self.link.work_lock, self.link.work = server.route, server._work_lock, lambda: server._work[0]
        self.link.invalidate()

        def run_ssh(command, text=True, **kwargs):
            self.reached.append(command[-2])  # the alias this command goes to
            self.connections.append(self.connection(command))
            self.started.set()
            self.assertTrue(self.finish.wait(5))
            if self.reply:
                return self.reply(text) if callable(self.reply) else self.reply
            out = next((data for data in LISTS.values() if (b"panels" in data) == ("panels" in command[-1])
                        and ("panels" in command[-1] or "-printf" in command[-1])), b"picture")
            return SimpleNamespace(returncode=0, stdout=out.decode() if text else out, stderr="" if text else b"")

        def stream(command, **kwargs):  # held like the others: while the process starts, a switch must get through
            self.reached.append(command[-2])
            self.connections.append(self.connection(command))
            self.started.set()
            self.assertTrue(self.finish.wait(5))
            return Video(io.BytesIO(b"video"))

        for target, name, value in (
                (server.frame_host, "run_ssh", run_ssh), (server, "ensure_master", lambda: None),
                (server, "_headset_view", lambda: run_ssh(["frame", "view"], text=False).stdout),
                (server, "subprocess", mock.Mock(wraps=server.subprocess, Popen=stream, TimeoutExpired=subprocess.TimeoutExpired))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def get(self, path, device=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        conn.request("GET", path, headers={"X-Frame-UI": server.UI_KEY, **({"X-Frame-Device": device} if device else {})})
        reply = conn.getresponse()
        body = reply.read()
        conn.close()
        return reply.status, body, reply.getheader("X-Capture-Source")

    def connection(self, command):
        """Whose address, key and shared connection an ssh command uses."""
        options = dict(re.findall(r"(HostName|HostKeyAlias|ControlPath)=(\S+)", " ".join(command)))
        names = {self.a: "A", self.b: "B"}
        return (command[-2], options.get("HostName"),
                *(next((name for id_, name in names.items() if id_ in options.get(option, "")), None)
                  for option in ("HostKeyAlias", "ControlPath")))

    def test_a_picture_comes_from_the_headset_the_page_shows(self):
        for path, source in {**PICTURES, HEADSET_VIEW: "steamvr"}.items():
            for device in (self.a, None):  # None: the page on the headset itself, and other callers
                with self.subTest(path=path, device=device):
                    self.reached.clear()
                    self.assertEqual(self.get(path, device), (200, b"picture", source))
                    self.assertEqual(self.reached, ["frame"])
        self.assertEqual(self.get(STREAM, self.a)[:2], (200, b"video"))
        self.assertEqual(json.loads(self.get("/api/panels", self.a)[1]), {"panels": []})
        self.assertEqual([s["file"] for s in json.loads(self.get("/api/shots", self.a)[1])["shots"]], [SHOT])

    def test_video_keeps_the_checked_key_for_the_fixed_route_until_exit(self):
        original = server.fixed_to_headset
        paths = []

        def switch_after_selection(meant):
            fixed = original(meant)
            self.assertEqual(self.switch(self.b)[0], 200)
            return fixed

        def stream(command, **kwargs):
            self.assertEqual(command[-2], "frame")
            key = Path(next(arg.split("=", 1)[1].strip('"') for arg in command if arg.startswith("UserKnownHostsFile=")))
            paths.append(key)
            self.assertNotEqual(key, server.frame_devices.known_hosts(self.a))
            self.assertIn(b"QUFBQQ==", key.read_bytes())
            return Video(io.BytesIO(b"video"))

        with mock.patch.object(server, "fixed_to_headset", switch_after_selection), \
                mock.patch.object(server.subprocess, "Popen", stream):
            self.assertEqual(self.get(STREAM, self.a)[:2], (200, b"video"))
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())

    def test_unpaired_panel_read_leaves_first_contact_to_the_connector(self):
        device = self.link.reg.add_device("new-headset", hosts=["192.0.2.23"])
        self.link.use(device["id"])
        self.assertIn("StrictHostKeyChecking=accept-new", server.SSH)
        path = "/api/screenshot?view=panel&window=7&display=:0"
        with mock.patch.object(self.link, "ensure") as ensure:
            status, body, _ = self.get(path, device["id"])
        ensure.assert_called_once_with(wait=0)
        self.assertEqual(status, 502)
        self.assertIn(b"key", body)
        self.assertEqual(self.reached, [])
        self.assertEqual(self.switch(self.b)[0], 200)

    def test_after_another_window_switches_nothing_is_read(self):
        self.assertEqual(self.switch(self.b)[0], 200)
        for path in (*READS, HEADSET_VIEW):
            with self.subTest(path=path):
                status, body, _ = self.get(path, self.a)
                self.assertEqual(status, 409, body)
                self.assertIn(b"switched headsets", body)
        self.assertEqual(self.reached, [])

    def test_a_switch_never_waits_for_a_picture_a_list_or_a_video(self):
        for path in READS:
            with self.subTest(path=path):
                self.reached.clear(), self.started.clear(), self.finish.clear()
                self.addCleanup(self.finish.set)
                done = []
                take = threading.Thread(target=lambda: done.append(self.get(path, self.a)))
                take.start()
                self.assertTrue(self.started.wait(5))
                self.assertEqual(self.switch(self.b)[0], 200)
                self.assertEqual(done, [])  # the switch is through while the picture is still being read
                self.finish.set()
                take.join(5)
                self.assertEqual((done[0][0], self.reached), (200, ["frame"]))  # still the headset it named
                self.assertEqual(self.switch(self.a)[0], 200)

    def test_a_page_of_thumbnails_does_not_hold_up_a_switch(self):
        reading, go_on, leave = threading.Semaphore(0), threading.Semaphore(0), threading.Event()

        def held(*args, **kwargs):  # a thumbnail that is being read until both switches are done
            reading.release()
            self.assertTrue(go_on.acquire(timeout=20))
            return SimpleNamespace(returncode=0, stdout=b"picture", stderr=b"")

        def page():
            while not leave.is_set():
                self.get(f"/api/shots/image?id=1/620/{SHOT}&thumb=1", self.a)

        with mock.patch.object(server.frame_host, "run_ssh", held):
            loading = threading.Thread(target=page)
            loading.start()
            for _ in range(5):
                self.assertTrue(reading.acquire(timeout=20))
                try:
                    self.assertEqual([self.switch(d)[0] for d in (self.b, self.a)], [200, 200])
                finally:
                    go_on.release()
            leave.set()
            go_on.release()  # one more may have started
            loading.join(20)
            self.assertFalse(loading.is_alive())

    def test_a_switch_is_never_refused_while_the_headset_is_checked(self):
        real_active, real_fix = self.link.active_device, server.fixed_to_headset
        real_id = server.server_ssh.picture_device_id
        for path in READS:
            for call in (1, 2, 3):  # each time the check looks up the headset in use
                with self.subTest(path=path, call=call):
                    self.assertEqual(self.switch(self.a)[0], 200)
                    self.reached.clear()
                    paused, go_on, looked, checking = threading.Event(), threading.Event(), [], []

                    def pause(device):
                        if threading.get_ident() in checking:
                            looked.append(1)
                            if len(looked) == call:
                                paused.set()
                                self.assertTrue(go_on.wait(5))
                        return device

                    def fix(meant=None):
                        checking.append(threading.get_ident())
                        try:
                            return real_fix(meant)
                        finally:
                            checking.clear()

                    taken, switched, door = [], [], Door(server._work_lock)
                    with mock.patch.object(self.link, "active_device", lambda: pause(real_active())), \
                            mock.patch.object(server.server_ssh, "picture_device_id", lambda: pause(real_id())), \
                            mock.patch.object(server, "fixed_to_headset", fix), \
                            mock.patch.object(server, "_work_lock", door), mock.patch.object(self.link, "work_lock", door):
                        take = threading.Thread(target=lambda: taken.append(self.get(path, self.a)[0]))
                        take.start()
                        self.assertTrue(paused.wait(5))
                        door.watching = True
                        other = threading.Thread(target=lambda: switched.append(self.switch(self.b)[0]))
                        other.start()
                        self.assertTrue(door.reached.wait(20))  # the switch has met the check
                        if not door.waits:
                            other.join(20)  # nothing holds it up, so see how it ends before the check goes on
                        go_on.set()
                        other.join(20)
                        take.join(20)
                    self.assertEqual(switched, [200])
                    self.assertIn(taken, ([200], [409]))
                    self.assertLessEqual(set(self.reached), {"frame"})

    def test_the_connection_stays_fixed_once_it_is_settled(self):
        """A switch between settling the connection and starting the process, where nothing else can stop it."""
        to_a = ("frame", "192.0.2.1", "A", "A" if server.frame_host.MUX else None)  # Windows shares no connections
        real_fix = server.fixed_to_headset

        def there_and_back():
            self.assertEqual([self.switch(d)[0] for d in (self.b, self.a)], [200, 200])

        def first_fails(text):
            """Windows refuses ~/.ssh/config once. ssh() repairs it and tries again, and a switch comes in between."""
            if len(self.connections) == 1:
                self.assertEqual(self.switch(self.b)[0], 200)
                return SimpleNamespace(returncode=255, stdout="" if text else b"", stderr="refused" if text else b"refused")
            self.reply = None
            return SimpleNamespace(returncode=0, stdout='{"panels": []}' if text else b"picture", stderr="" if text else b"")

        for title, before, between, reply, expected in (
                ("nothing happens", None, None, None, [to_a]),
                ("another window switches", None, lambda: self.switch(self.b), None, [to_a]),
                ("it switches there and back", None, there_and_back, None, [to_a]),
                ("it switched there and back just before", there_and_back, None, None, [to_a]),
                ("ssh() tries again after a switch", None, None, first_fails, [to_a, to_a]),
                ("A's address is B's as well now", None, lambda: self.switch(self.b), None, [to_a])):
            if title.startswith("A's address"):
                self.link.reg.add_address(self.b, "192.0.2.1", first=True)
            for path in READS if reply is None else READS[:-1]:  # a video that doesn't start isn't tried again
                with self.subTest(title, path=path):
                    self.assertEqual(self.switch(self.a)[0], 200)
                    if before:
                        before()
                    self.reply = reply
                    self.connections.clear()

                    def fix(meant=None):
                        settled = real_fix(meant)
                        if between:
                            between()
                        return settled

                    with mock.patch.object(server, "fixed_to_headset", fix), \
                            mock.patch.object(server, "repair_ssh_config", lambda error: error in ("refused", b"refused")):
                        self.assertEqual(self.get(path, self.a)[0], 200)
                    self.assertEqual(self.connections, expected)

    def test_the_headset_view_still_counts_as_work(self):
        self.finish.clear()
        self.addCleanup(self.finish.set)
        take = threading.Thread(target=self.get, args=(HEADSET_VIEW, self.a))
        take.start()
        self.assertTrue(self.started.wait(5))
        self.assertEqual(self.switch(self.b)[0], 400)
        self.finish.set()
        take.join(5)

    def test_a_switch_while_connecting_is_refused(self):
        for path in READS:
            with self.subTest(path=path):
                self.assertEqual(self.switch(self.a)[0], 200)
                with mock.patch.object(server, "ensure_master", lambda: self.assertEqual(self.switch(self.b)[0], 200)):
                    self.assertEqual(self.get(path, self.a)[0], 409)
        self.assertEqual(self.reached, [])

    def test_steams_clips_are_the_headsets_the_page_shows(self):
        with mock.patch.object(server.frame_clips, "list_clips", lambda run, device_id: {"of": device_id}):
            self.assertEqual(json.loads(self.get("/api/clips", self.a)[1]), {"of": self.a})
            self.assertEqual(self.switch(self.b)[0], 200)
            self.assertEqual(self.get("/api/clips", self.a)[0], 409)
            self.assertEqual(json.loads(self.get("/api/clips")[1]), {"of": self.b})

    def hold_alias(self):
        link = self.link
        link.override = link.session_alias = "test-alias"
        with mock.patch.object(server.frame_link, "ssh_g", return_value=("192.0.2.41", 22, "tester", False)), \
                mock.patch.object(link, "attempt", return_value=True):
            link.connect(["test"])
        old = link.snapshot()["device"]["id"]
        self.assertEqual(old, "alias-test-alias")
        self.assertIn("HostName=192.0.2.41", server.SSH)
        self.install = contextlib.ExitStack()
        self.addCleanup(self.install.close)
        self.install.enter_context(server.working(old))
        return old

    def defer_alias(self):
        old, link = self.hold_alias(), self.link
        self.save_alias()
        saved = link.active_device()["id"]
        self.assertNotEqual(saved, old)
        return old, saved

    def save_alias(self):
        link = self.link
        fd = server.frame_devices
        fd.ssh_config().write_text("\n".join([fd.begin_mark("test-alias"), "Host test-alias",
            "  HostName 192.0.2.42", "  User tester", "  Port 22", fd.end_mark("test-alias"), ""]), encoding="utf-8")
        with mock.patch.object(fd, "_keygen", return_value=None):
            link.watch_config()
        self.assertTrue(link.deferred)

    def test_input_status_and_queue_are_only_for_the_displayed_headset(self):
        self.assertEqual(self.switch(self.b)[0], 200)
        status = {"state": "ready", "focus": 7}
        with mock.patch.object(server, "_touch", status=status) as touch, \
                mock.patch.object(server, "_kde_queue", [{"key": "x"}]), mock.patch.object(server, "_kde_error", None):
            for path in ("/api/input", "/api/touch"):
                with self.subTest(path=path):
                    code, body, _ = self.get(path, self.a)
                    self.assertEqual(code, 409)
                    self.assertTrue({"focus", "queued", "state"}.isdisjoint(json.loads(body)))
                    expected = dict(status, queued=1) if path == "/api/input" else status
                    self.assertEqual(json.loads(self.get(path, self.b)[1]), expected)
                    self.assertEqual(json.loads(self.get(path)[1]), expected)
            touch.send.assert_not_called()
            touch.start.assert_not_called()

    def test_input_status_rechecks_after_the_snapshot_without_reserving_work(self):
        # Hold each part of a read while another window switches away and back.
        for path in ("/api/input", "/api/touch"):
            with self.subTest(path=path), contextlib.ExitStack() as patches:
                held, release = threading.Event(), threading.Event()
                response = []

                def slow(*args):
                    held.set()
                    if not release.wait(5):
                        raise TimeoutError("switch blocked by an input poll")
                    return {"state": "ready", "focus": 7, "queued": 1}

                touch = patches.enter_context(mock.patch.object(server, "_touch", status={"state": "ready"}))
                if path == "/api/input":
                    patches.enter_context(mock.patch.object(server, "pad_status", slow))
                else:
                    type(touch).status = mock.PropertyMock(side_effect=slow)
                poll = threading.Thread(target=lambda: response.append(self.get(path, self.a)))
                poll.start()
                try:
                    self.assertTrue(held.wait(3))
                    self.assertEqual(self.switch(self.b)[0], 200)
                    self.assertEqual(self.switch(self.a)[0], 200)
                finally:
                    release.set()
                    poll.join(5)
                self.assertFalse(poll.is_alive())
                self.assertEqual(response[0][0], 409)
                touch.send.assert_not_called()

    def test_input_status_follows_the_published_alias_during_an_install(self):
        old, saved = self.defer_alias()
        for path in ("/api/input", "/api/touch"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path, old)[0], 200)
                self.assertEqual(self.get(path, saved)[0], 409)
                self.assertEqual(self.get(path + "?start=1", old)[0], 409)
        self.install.close()
        self.link.watch_config()
        for path in ("/api/input", "/api/touch"):
            self.assertEqual(self.get(path, old)[0], 409)
            self.assertEqual(self.get(path, saved)[0], 200)

    def check_input_handoff(self, control):
        self.link.control = control
        old = self.hold_alias()
        touch, keyboard = server.TouchAgent(), server.InputAgent(packages=[])
        workers = []

        def start_touch():
            proc = mock.Mock(stdin=io.BytesIO())
            proc.poll.return_value = None
            touch.proc, touch.status = proc, {"state": "ready"}
            workers.append((self.connection([*server.SSH, server.FRAME, "touch"])[1], proc))

        # Pause the Unicode batch during the normal delay after gamescope typing.
        waiting, release = threading.Event(), threading.Event()

        def wait_for_typing(timeout):
            waiting.set()
            release.wait(5)
            return cancel.is_set()

        def post(device, event):
            return self.post("/api/input", {"events": [event]}, device)

        with mock.patch.multiple(server, _touch=touch, _input=keyboard), \
                mock.patch.object(touch, "start", start_touch), \
                mock.patch.object(keyboard, "start") as launch, \
                mock.patch.object(self.link, "attempt", return_value=True), \
                mock.patch.object(self.link, "close_master"):
            server.reset_pad_route()
            try:
                cancel = server._kde_cancel
                cancel.wait = wait_for_typing
                old_keyboard = mock.Mock(stdin=io.BytesIO())
                old_keyboard.poll.return_value = None
                keyboard.proc, keyboard.status = old_keyboard, {"state": "ready"}
                self.assertEqual(self.get("/api/input?start=1", old)[0], 200)
                self.assertTrue(post(old, {"key": "a" * 125})[1]["sent"])
                self.assertEqual(post(old, {"key": "é"})[1]["queued"], 1)
                worker = server._kde_worker[0]
                self.assertTrue(waiting.wait(2))
                generation = keyboard.generation
                self.save_alias()
                saved = self.link.active_device()["id"]
                with mock.patch.object(server.frame_host, "make_private"):
                    server.frame_devices.pin_key(saved, "ssh-ed25519", "QUFBQQ==")
                self.assertFalse(cancel.is_set(), "saving a deferred alias leaves running work alone")
                self.install.close()
                self.link.watch_config()
                self.assertEqual(self.link.snapshot()["device"]["id"], saved)
                release.set()
                worker.join(3)
                self.assertFalse(worker.is_alive())
                with self.subTest(delivery="delayed text"):
                    self.assertEqual(old_keyboard.stdin.tell(), 0)
                    self.assertTrue(cancel.is_set())
                    self.assertEqual(len(server._kde_queue), 0)
                    self.assertGreater(keyboard.generation, generation)
                    old_keyboard.terminate.assert_called_once()
                    launch.assert_not_called()
                self.assertEqual(post(old, {"singleclick": True})[0], 409)
                self.assertEqual(self.get("/api/input?start=1", saved)[0], 200)
                self.assertTrue(post(saved, {"singleclick": True})[1]["sent"])
                self.assertEqual([host for host, _ in workers], ["192.0.2.41", "192.0.2.42"])
                self.assertTrue(workers[0][1].stdin.closed)
                self.assertEqual([e["down"] for e in json.loads(workers[1][1].stdin.getvalue())], [True, False])
                # Re-applying the same identity must not interrupt the new helper.
                self.link.connect(["network"])
                self.assertIs(touch.proc, workers[1][1])
                self.assertEqual(self.switch(self.b)[0], 200)
                self.assertTrue(workers[1][1].stdin.closed)
            finally:
                release.set()
                server.reset_pad_route()

    def test_input_handoff_with_shared_connection(self):
        self.check_input_handoff("shared")

    def test_input_handoff_without_shared_connection(self):
        self.check_input_handoff(None)

    def test_input_launch_that_finishes_after_same_alias_handoff_is_closed(self):
        self.hold_alias()
        touch = server.TouchAgent()
        entered, release = threading.Event(), threading.Event()
        proc = mock.Mock(stdin=io.BytesIO(), stdout=[b'{"state":"ready"}\n'])

        def launch(command, **kwargs):
            self.assertIn("HostName=192.0.2.41", command)
            entered.set()
            self.assertTrue(release.wait(5))
            return proc

        with mock.patch.object(server, "_touch", touch), mock.patch.object(server.subprocess, "Popen", launch):
            thread = threading.Thread(target=touch._launch, args=(touch.generation,))
            thread.start()
            try:
                self.assertTrue(entered.wait(3))
                self.save_alias()
                self.install.close()
                self.link.watch_config()
            finally:
                release.set()
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertTrue(proc.stdin.closed)
            self.assertIsNone(touch.proc)
            self.assertEqual(touch.status["state"], "off")

    def test_wizard_save_keeps_the_alias_active_and_the_saved_headset_selectable(self):
        old = self.hold_alias()
        setup = server.frame_setup
        path = "/api/setup/pair-devkit"
        with mock.patch.object(setup, "ensure_keys", return_value={"devkit_pub": "ssh-rsa fixture", "comment": "fixture"}), \
                mock.patch.object(setup.frame_connect, "fetch_login", return_value="tester"), \
                mock.patch.object(setup.frame_connect, "register", return_value=(True, "Registered")), \
                mock.patch.object(server.frame_devices, "seed_pin", return_value=False):
            code, approved = self.post(path, {"alias": "test-alias", "host": "192.0.2.42", "defer_activation": True})
            self.assertEqual(code, 200)
            code, paired = self.post(path, {"approval": approved["approval"]})
        self.assertEqual(code, 200)
        self.assertIsNone(paired["route_generation"])
        saved = paired["device"]["id"]
        use = {"action": "use", "id": saved, "pairing_id": paired["pairing_id"]}
        self.link.watch_config()
        self.assertFalse(self.link.deferred)  # the wizard already imported the block
        self.assertEqual(self.post("/api/devices", use)[0], 400)
        code, renamed = self.post("/api/devices", {"action": "update", "id": saved, "name": "Renamed"})
        self.assertEqual(code, 200)
        self.assertEqual(renamed["active"], old)
        for busy in (True, False):
            if not busy:
                self.install.close()
                self.link.watch_config()
            connection = json.loads(self.get("/api/connection")[1])
            view = json.loads(self.get("/api/devices")[1])
            self.assertEqual(view["active"], connection["device"]["id"])
            self.assertEqual([d["id"] for d in view["devices"] if d["active"]], [old])
            entry = next(d for d in view["devices"] if d["id"] == saved)
            self.assertEqual((entry["name"], entry["active"]), ("Renamed", False))
            self.assertEqual(self.get("/api/screenshot", old)[0], 200)
            self.assertEqual(self.connections[-1][1], "192.0.2.41")
            self.assertEqual(self.get("/api/screenshot", saved)[0], 409)
            for target in (old, saved):
                self.assertEqual(self.post("/api/volume", {"muted": True}, target)[0], 409)
        code, result = self.post("/api/devices", use)
        self.assertEqual(code, 200)
        self.assertEqual(result["active"], saved)
        self.assertEqual(self.link.snapshot()["device"]["id"], saved)
        self.assertIn("HostName=192.0.2.42", server.SSH)
        self.assertEqual(self.get("/api/screenshot", old)[0], 409)
        self.assertEqual(self.switch(self.b)[0], 200)
        self.assertEqual(self.get("/api/screenshot", saved)[0], 409)
        self.assertEqual(self.switch(saved)[0], 200)  # the Devices button has no wizard token
        self.assertIn("HostName=192.0.2.42", server.SSH)

    def test_deferred_rename_keeps_the_route_and_published_identity_together(self):
        old, saved = self.defer_alias()
        code, view = self.post("/api/devices", {"action": "update", "id": saved, "name": "Renamed"})
        self.assertEqual(code, 200)
        self.assertEqual(self.link.reg.get(saved)["name"], "Renamed")
        self.assertEqual(json.loads(self.get("/api/connection")[1])["device"]["id"], old)
        self.assertEqual(view["active"], old)
        self.assertEqual(self.get("/api/screenshot", old)[0], 200)
        self.assertEqual(self.connections[-1][1], "192.0.2.41")
        self.assertEqual(self.post("/api/volume", {"muted": True}, old)[0], 409)
        self.install.close()
        self.link.watch_config()
        self.assertEqual(self.link.snapshot()["device"]["id"], saved)
        self.assertEqual(self.link.snapshot()["device"]["name"], "Renamed")
        self.assertIn("HostName=192.0.2.42", server.SSH)
        self.assertEqual(self.get(HEADSET_VIEW, old)[0], 409)
        self.assertEqual(self.post("/api/devices", {"action": "update", "id": saved, "name": "Desk"})[0], 200)
        self.assertEqual(self.link.snapshot()["device"]["name"], "Desk")

    def test_deferred_saved_id_cannot_read_or_change_the_old_route(self):
        old, saved = self.defer_alias()
        self.reply = lambda text: SimpleNamespace(returncode=0, stdout='{}' if text else b'picture', stderr="")
        for path in (*READS, HEADSET_VIEW, "/api/status"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path, saved)[0], 409)
        self.assertEqual(self.post("/api/volume", {"muted": True}, saved)[0], 409)
        self.assertEqual(self.reached, [])
        self.assertEqual(self.get("/api/status", old)[0], 200)
        self.assertEqual(self.connections[-1][1], "192.0.2.41")
        # Even a stale publication that agrees with the registry cannot override the routed alias.
        self.reached.clear()
        with self.link.cond:
            self.link.kicks.clear()
        self.link.publish(device=self.link.public_device(self.link.active_device()), via={"host": "192.0.2.41"})
        self.assertIsNone(self.link.status_route(saved, self.link.snapshot()["status_id"]))
        self.assertEqual(self.get("/api/screenshot", saved)[0], 409)
        self.assertEqual(self.post("/api/volume", {"muted": True}, saved)[0], 409)
        self.assertEqual(self.reached, [])

    def test_deferred_headset_view_reads_the_published_alias_and_reserves_work(self):
        old, saved = self.defer_alias()
        counts = []

        def capture():
            counts.append(server._work[0])
            return b"picture"

        with mock.patch.object(server, "_headset_view", capture):
            self.assertEqual(self.get(HEADSET_VIEW, old), (200, b"picture", "steamvr"))
            self.assertEqual(self.get(HEADSET_VIEW, saved)[0], 409)
        self.assertGreater(counts[0], 1)
        self.assertEqual(server._work[0], 1)
        self.assertEqual(self.switch(self.b)[0], 400)
        self.assertEqual(self.post("/api/volume", {"muted": True}, old)[0], 409)

    def test_a_headset_saved_during_an_install_is_still_the_one_the_page_shows(self):
        """It was in use as just an ssh alias. Its new id reaches the page once the install has ended. Until then the page
        can read it, but not change it: the address it was saved with may be another headset's."""
        old, _ = self.defer_alias()
        self.assertEqual(server.fixed_to_headset(old)[0], old)
        with mock.patch.object(server.frame_clips, "list_clips", lambda run, device_id: {"of": device_id}):
            self.assertEqual(json.loads(self.get("/api/clips", old)[1]), {"of": old})
        for path in (*READS, "/api/clips"):
            with self.subTest(path=path), mock.patch.object(server.frame_clips, "list_clips", lambda run, device_id: {}):
                self.assertEqual(self.get(path, old)[0], 200)
                self.assertEqual(self.get(path, "alias-frame-2")[0], 409)
        self.reached.clear()
        self.assertEqual(self.post("/api/travel", {"action": "on"}, old)[0], 409)
        self.assertEqual(self.reached, [])
        self.install.close()
        self.link.watch_config()
        self.assertEqual(self.get("/api/screenshot", old)[0], 409)
        self.assertEqual(self.switch(self.b)[0], 200)
        self.assertEqual(self.get("/api/screenshot", old)[0], 409)

    def test_a_reconnect_changes_the_route_and_the_headset_it_names_at_once(self):
        """Whoever gets the lock next must see both the old ones or both the new ones."""
        lock, link, seen = threading.Lock(), self.link, []

        class Watched:
            def __enter__(self):
                lock.acquire()

            def __exit__(self, *_):
                seen.append((link.alias, link.state["device"]["alias"]))
                lock.release()
        link.work_lock, link.attempt = Watched(), lambda device: True
        for headset, alias in ((self.a, "frame"), (self.b, "frame-2"), (self.a, "frame")):
            link.reg.set_active(headset)  # as another program does
            seen.clear()
            link.connect(["test"])
            self.assertEqual(set(seen), {(alias, alias)})

    def test_nothing_waits_while_a_headsets_key_is_read(self):
        def scan(device):
            self.started.set()
            self.assertTrue(self.finish.wait(20))
            return {"matches": True}
        self.finish.clear()
        self.addCleanup(self.finish.set)
        with mock.patch.object(self.link, "scan_identity", scan):
            ask = threading.Thread(target=self.post, args=("/api/devices", {"action": "identity-scan", "id": self.b}))
            ask.start()
            self.assertTrue(self.started.wait(5))
            free = server._work_lock.acquire(timeout=5)
            self.finish.set()
            ask.join(5)
        self.assertTrue(free)
        server._work_lock.release()

    def test_a_lost_connection_is_still_reported(self):
        self.reply = SimpleNamespace(returncode=255, stdout=b"", stderr=b"ssh: connect to host 192.0.2.1 port 22: Connection timed out")
        with mock.patch.object(self.link, "lost") as lost:
            self.assertNotEqual(self.get("/api/screenshot", self.a)[0], 200)
        lost.assert_called_once()
        self.assertEqual(lost.call_args[0][1], self.link.gen)

    def test_watching_live_does_not_hold_up_a_switch(self):
        chunks = iter([b"video"])

        def next_chunk(*args):
            chunk = next(chunks, None)
            if chunk is None:  # the first bytes were sent: the page is watching now
                self.started.set()
                self.assertTrue(self.finish.wait(5))
            return chunk

        self.finish.clear()
        self.addCleanup(self.finish.set)
        with mock.patch.object(server, "_next_chunk", next_chunk):
            watch = threading.Thread(target=self.get, args=(STREAM, self.a))
            watch.start()
            self.assertTrue(self.started.wait(5))
            self.assertEqual(self.switch(self.b)[0], 200)
            self.finish.set()
            watch.join(5)


@unittest.skipUnless(shutil.which("node"), "Node runs the page's capture code")
class PageCode(unittest.TestCase):
    def test_page(self):
        script = Path(__file__).resolve().parent / "picture_headset.cjs"
        run = subprocess.run(["node", "--test", str(script)], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
