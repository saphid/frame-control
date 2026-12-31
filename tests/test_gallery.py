"""Screenshot previews with synthetic Steam files and no SSH connection."""
import sandbox  # noqa: F401
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ui"))
import server


def shot(i):
    return f"1/42/20260101120000_{i}.jpg"


def query(count):
    return urlencode({"id": [shot(i) for i in range(count)]}, doseq=True)


class Gallery(unittest.TestCase):
    def setUp(self):
        self.link = SimpleNamespace(gen=7, active_device=lambda: {"id": "a", "name": "Test"}, routed_device={"id": "a"})
        self.headers = {"X-Frame-Device": "a", "X-Frame-Shot-Generation": "7"}
        for patch in (mock.patch.object(server, "LINK", self.link), mock.patch.object(server, "ssh")):
            patch.start()
            self.addCleanup(patch.stop)

    def read(self, ids, headers=None):
        return server.gallery_read("/api/shots/thumbs", ids, self.headers if headers is None else headers)[0]

    def test_bad_batches_rejected_before_transport(self):
        for ids in ("", query(33), query(1) + "&" + query(1), "id=../private", query(1) + "&id="):
            with self.assertRaises((server.Failure, ValueError)):
                self.read(ids)
        for headers in ({}, {"X-Frame-Device": "a"}, {**self.headers, "X-Frame-Device": "b"},
                        {**self.headers, "X-Frame-Shot-Generation": "6"}):
            with self.assertRaises(server.Failure):
                self.read(query(1), headers)
        server.ssh.assert_not_called()

    def test_obsolete_queued_previews_skip_setup(self):
        sent = mock.Mock()

        def setup(command, *, before_send, **kwargs):
            before_send()
            sent(command)
            return b"preview"

        server.ssh.side_effect = setup
        previews = (("/api/shots/image", query(1) + "&thumb=1"), ("/api/shots/thumbs", query(2)))
        for (path, ids), change in product(previews, ("generation", "link")):
            with self.subTest(path=path, change=change), mock.patch.object(server, "LINK", copy(self.link)) as link, \
                    mock.patch.object(server, "_shot_preview_lock") as gate:
                queued, admit = threading.Event(), threading.Event()

                def enter():
                    queued.set()
                    self.assertTrue(admit.wait(5))

                gate.__enter__.side_effect = enter
                sent.reset_mock()
                server.ssh.reset_mock()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    result = pool.submit(server.gallery_read, path, ids, self.headers)
                    try:
                        self.assertTrue(queued.wait(5))
                        if change == "link":
                            server.LINK = copy(link)  # same device and generation, new instance
                        else:
                            link.gen += 2  # switched away and back while waiting
                    finally:
                        admit.set()
                    with self.assertRaises(server.Failure) as error:
                        result.result(timeout=5)
                self.assertEqual(error.exception.status, 409)
                sent.assert_not_called()
                server.ssh.assert_not_called()

    def test_preview_route_can_become_known_during_setup(self):
        def setup(command, *, before_send, **kwargs):
            self.link.routed_device = {"id": "a"}
            before_send()
            return payload

        server.ssh.side_effect = setup
        for path, ids, payload in (("/api/shots/image", query(1) + "&thumb=1", b"a"),
                                   ("/api/shots/thumbs", query(2), b"\x00\x00\x00\x01a" * 2)):
            with self.subTest(path=path):
                self.link.routed_device = None
                self.assertEqual(server.gallery_read(path, ids, self.headers)[0], payload)

    def test_switch_before_dispatch_and_during_read(self):
        def switched(command, *, before_send, **kwargs):
            self.link.routed_device = {"id": "b"}
            before_send()
            self.fail("sent to the wrong device")

        server.ssh.side_effect = switched
        for path, ids in [("/api/shots", ""), ("/api/shots/thumbs", query(1)),
                          ("/api/shots/image", query(1) + "&thumb=1")]:
            with self.assertRaises(server.Failure) as error:
                server.gallery_read(path, ids, self.headers)
            self.assertEqual(error.exception.status, 409)

        def late(command, *, before_send, **kwargs):
            before_send()
            self.link.gen += 2  # away and back to the same device
            return b"late"

        self.link.routed_device = {"id": "a"}
        server.ssh.side_effect = late
        with self.assertRaises(server.Failure) as error:
            self.read(query(2))
        self.assertEqual(error.exception.status, 409)
        self.assertFalse(server._shot_preview_lock.locked())

    @unittest.skipUnless(sys.platform.startswith("linux"), "SteamOS shell commands")
    def test_actual_commands_bound_data_and_preserve_full_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            def local(cmd, before_send, stdin=None, **kwargs):
                if before_send:
                    before_send()
                return subprocess.check_output(["/bin/sh", "-c", cmd], cwd=folder, input=stdin, timeout=10)

            server.ssh.side_effect = local

            def write(i, data, thumb=True):
                path = Path(folder) / server.shot_path(shot(i), thumb)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)

            payload = b"x" * server.SHOT_THUMB_BYTES
            for i in range(32):
                write(i, payload)
            frame = len(payload).to_bytes(4, "big") + payload
            self.assertEqual(self.read(query(32)), frame * 32)
            server.ssh.assert_called_once()
            write(0, b"")
            write(0, b"original", False)
            write(1, payload + b"x")
            write(2, b"\0\n")
            self.assertEqual(self.read(query(4)), bytes(8) + b"\0\0\0\2\0\n" + frame)
            with mock.patch.object(server, "SHOT_FALLBACK_BYTES", 8):
                self.assertEqual(server.shot_image(query(1) + "&thumb=1")[0], b"original")
                write(0, b"too large", False)
                with self.assertRaises(server.Failure) as error:
                    server.shot_image(query(1) + "&thumb=1")
                self.assertEqual(error.exception.status, 413)
                self.assertEqual(server.shot_image(query(1))[0], b"too large")

    @unittest.skipUnless(shutil.which("node"), "Node exercises the mounted Capture UI")
    def test_capture(self):
        subprocess.run(["node", "--test", str(ROOT / "tests/gallery.cjs")], check=True, timeout=30)
