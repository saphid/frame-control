"""Pictures of a headset's screen only come from the headset the page is showing, and don't hold up a switch: the real
server and headset list, over real HTTP. Only the commands that would reach a headset are replaced."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import http.client
import io
import json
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
                (server, "subprocess", mock.Mock(wraps=server.subprocess, Popen=stream))):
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
        for path in READS:
            for call in (1, 2, 3):  # each time the check looks up the headset in use
                with self.subTest(path=path, call=call):
                    self.assertEqual(self.switch(self.a)[0], 200)
                    self.reached.clear()
                    paused, go_on, looked, checking = threading.Event(), threading.Event(), [], []

                    def active():
                        device = real_active()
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
                    with mock.patch.object(self.link, "active_device", active), mock.patch.object(server, "fixed_to_headset", fix), \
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

    def test_a_headset_saved_during_an_install_is_still_the_one_the_page_shows(self):
        """It was in use as just an ssh alias. Its new id reaches the page once the install has ended. Until then the page
        can read it, but not change it: the address it was saved with may be another headset's."""
        with self.link.cond:
            self.link.state["device"] = {"id": "alias-frame", "name": "frame"}
        for path in (*READS, "/api/clips"):
            with self.subTest(path=path), mock.patch.object(server.frame_clips, "list_clips", lambda run, device_id: {}):
                self.assertEqual(self.get(path, "alias-frame")[0], 200)
                self.assertEqual(self.get(path, "alias-frame-2")[0], 409)
        self.reached.clear()
        self.assertEqual(self.post("/api/travel", {"action": "on"}, "alias-frame")[0], 409)
        self.assertEqual(self.reached, [])
        with self.link.cond:
            self.link.state["device"] = {"id": self.a, "name": "frame"}  # the install has ended: the route may be new too
        self.assertEqual(self.get("/api/screenshot", "alias-frame")[0], 409)
        with self.link.cond:
            self.link.state["device"] = {"id": "alias-frame", "name": "frame"}
        self.assertEqual(self.switch(self.b)[0], 200)
        self.assertEqual(self.get("/api/screenshot", "alias-frame")[0], 409)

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
            return {}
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
