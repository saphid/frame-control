"""Phone actions around a headset switch: the real server and headset list, over real HTTP.
Only the step that would reach a headset is replaced, and it records which one it would reach."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ui"))
import frame_devices  # noqa: E402
import frame_link  # noqa: E402
import server  # noqa: E402

ACTIONS = ({"action": "unpair", "device": "0123456789abcdef0123456789abcdef"}, {"action": "disable"}, {"action": "update"})


class HeadsetPair(unittest.TestCase):
    """The real server with headsets A and B saved, and A in use."""
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        registry = frame_devices.Registry(Path(folder.name) / "devices.json")
        self.a = registry.add_device("frame", hosts=["192.0.2.1"])["id"]
        self.b = registry.add_device("frame-2", hosts=["192.0.2.2"])["id"]
        registry.set_active(self.a)
        # No connector thread: nothing here opens a connection.
        self.link = frame_link.Link(registry, env_alias=None, mux_base=["false"], control="x",
                                    apply=lambda alias, opts: None, explain=lambda *args: {})
        self.reached, self.started, self.finish = [], threading.Event(), threading.Event()
        self.finish.set()

        def helper(*args, **kwargs):
            self.reached.append(self.link.active_device()["id"])
            self.started.set()
            self.assertTrue(self.finish.wait(20))
            self.reached.append(self.link.active_device()["id"])
            return {"enabled": False, "error": None}

        for name, value in (("LINK", self.link), ("run_helper", helper)):
            patch = mock.patch.object(server, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        httpd = server.LoopbackServer(("127.0.0.1", 0), server.Handler)
        self.port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

    def post(self, path, body, device=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        headers = {"X-Frame-UI": server.UI_KEY, "Content-Type": "application/json"}
        if device:
            headers["X-Frame-Device"] = device
        conn.request("POST", path, body=json.dumps(body).encode(), headers=headers)
        reply = conn.getresponse()
        data = json.loads(reply.read())
        conn.close()
        return reply.status, data

    def switch(self, device):
        return self.post("/api/devices", {"action": "use", "id": device})


class PhoneActionsAcrossASwitch(HeadsetPair):
    def test_a_switch_between_the_click_and_the_request_reaches_no_headset(self):
        for body in ACTIONS:
            with self.subTest(action=body["action"]):
                self.assertEqual(self.switch(self.b)[0], 200)
                status, reply = self.post("/api/phone", body, device=self.a)  # clicked while A was shown
                self.assertEqual(status, 409, reply)
                self.assertIn("switched headsets", reply["error"])
                self.assertEqual(self.reached, [])
                self.assertEqual(self.switch(self.a)[0], 200)

    def test_a_switch_waits_until_a_running_action_has_finished(self):
        for body in ACTIONS:
            with self.subTest(action=body["action"]):
                self.reached.clear()
                self.started.clear()
                self.finish.clear()
                done = []
                click = threading.Thread(target=lambda: done.append(self.post("/api/phone", body, device=self.a)))
                click.start()
                self.addCleanup(self.finish.set)
                self.assertTrue(self.started.wait(20))
                status, reply = self.switch(self.b)
                self.assertEqual(status, 400, reply)
                self.assertIn("Wait for what's running", reply["error"])
                self.finish.set()
                click.join(20)
                self.assertEqual(done[0][0], 200, done)
                self.assertEqual(self.reached, [self.a, self.a])  # the same headset from start to end
                self.assertEqual(self.switch(self.b)[0], 200)
                self.assertEqual(self.switch(self.a)[0], 200)


if __name__ == "__main__":
    unittest.main()
