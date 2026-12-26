"""Remote desktop to the Frame (frame_host.open_rdp) on each computer, with the client
launch stubbed and a real socket standing in for the Frame's xrdp. Also the server
staying quiet when the page goes away mid-reply, which on Windows is
ConnectionAbortedError (WinError 10053).

Run: python3 -m unittest discover -s tests
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import email.message
import io
import json
import socket
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_host  # noqa: E402
import server  # noqa: E402


def platform(name):
    """Patches frame_host to behave as on `name` ("mac", "windows" or "linux")."""
    return mock.patch.multiple(frame_host, MAC=name == "mac", WINDOWS=name == "windows",
                               LINUX=name == "linux")


class OpenRdp(unittest.TestCase):
    def setUp(self):
        self.xrdp = socket.socket()
        self.xrdp.bind(("127.0.0.1", 0))
        self.xrdp.listen(4)
        self.addCleanup(self.xrdp.close)
        port = mock.patch.object(frame_host, "RDP_PORT", self.xrdp.getsockname()[1])
        port.start()
        self.addCleanup(port.stop)
        self.spawned = []
        self.real_spawn = frame_host._spawn
        spawn = mock.patch.object(frame_host, "_spawn", self.spawned.append)
        spawn.start()
        self.addCleanup(spawn.stop)
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.cache = Path(cache.name)
        where = mock.patch.object(frame_host, "cache_dir", lambda *p: self.cache.joinpath(*p))
        where.start()
        self.addCleanup(where.stop)

    def test_windows_signs_in_as_steamos(self):
        # The report: mstsc /v:HOST alone offers the Windows account, which xrdp rejects.
        with platform("windows"):
            message = frame_host.open_rdp("frame", "127.0.0.1")
        self.assertEqual(len(self.spawned), 1)
        argv = self.spawned[0]
        self.assertEqual(argv[0], "mstsc.exe")
        self.assertNotIn("/v:127.0.0.1", argv)
        rdp = Path(argv[1])
        self.assertEqual(rdp.suffix, ".rdp")
        data = rdp.read_bytes()  # CRLF lines, as mstsc writes them, however this OS ends lines
        self.assertNotIn(b"\r\r", data)
        lines = data.decode("utf-8").split("\r\n")
        self.assertIn("full address:s:127.0.0.1", lines)
        self.assertIn("username:s:steamos", lines)
        self.assertIn("steamos", message)
        self.assertIn("Developer Mode password", message)
        self.assertIn("certificate", message)
        self.assertIn("Connect", message)

    def test_nothing_listening_says_why_and_opens_nothing(self):
        self.xrdp.close()
        for name in ("windows", "mac", "linux"):
            with self.subTest(name), platform(name), self.assertRaises(frame_host.Unreachable) as cm:
                frame_host.open_rdp("frame", "127.0.0.1")
            self.assertIn("Developer Mode", str(cm.exception))
            self.assertIn(f"port {frame_host.RDP_PORT} refused", str(cm.exception))
        self.assertEqual(self.spawned, [])

    def test_says_which_way_it_failed(self):
        # Only a refused port says xrdp is off; a wrong address or a silent network say so instead.
        for error, says in ((socket.gaierror(8, "nodename nor servname provided"), "Devices tab"),
                            (socket.timeout("timed out"), "didn't answer"),
                            (OSError(65, "No route to host"), "didn't answer")):
            with self.subTest(says), mock.patch.object(frame_host.socket, "create_connection", side_effect=error), \
                    platform("windows"), self.assertRaises(frame_host.Unreachable) as cm:
                frame_host.open_rdp("frame", "frame.local")
            self.assertIn(says, str(cm.exception))
            self.assertNotIn("refused", str(cm.exception))
        self.assertEqual(self.spawned, [])

    def test_server_says_it_as_the_persons_to_fix(self):
        # A 400 with the message, not a 500 filed as an error diagnostic.
        self.xrdp.close()
        with mock.patch.multiple(server, LOCAL=False, LINK=None, HOST_OPTS=["-o", "HostName=127.0.0.1"]), \
                self.assertRaises(server.Failure) as cm:
            server.open_thing({"what": "rdp"})
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("Developer Mode", str(cm.exception))

    def test_one_file_per_address(self):
        with platform("windows"):
            a, b = frame_host.rdp_file("192.168.1.5"), frame_host.rdp_file("fe80::1%eth0")
            c, d = frame_host.rdp_file("fe80::1%2"), frame_host.rdp_file("fe80::1:2")
        self.assertEqual(len({a, b, c, d}), 4)
        self.assertIn(b"full address:s:192.168.1.5\r\n", a.read_bytes())
        self.assertIn(b"full address:s:fe80::1%eth0\r\n", b.read_bytes())

    def test_address_cant_add_lines_to_the_file(self):
        with platform("windows"), self.assertRaises(frame_host.HostError):
            frame_host.rdp_file("frame\r\nusername:s:root")
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_linux_clients_get_the_user(self):
        for client in ("remmina", "xfreerdp3", "xfreerdp"):
            with self.subTest(client), platform("linux"), mock.patch.object(frame_host, "which",
                    lambda n, *e: f"/usr/bin/{n}" if n == client else None):
                self.spawned.clear()
                message = frame_host.open_rdp("frame", "127.0.0.1")
                expected = (["remmina", "-c", "rdp://steamos@127.0.0.1"] if client == "remmina" else
                            [client, "/v:127.0.0.1", "/u:steamos", "/dynamic-resolution"])
                self.assertEqual(self.spawned, [expected])
                self.assertIn("steamos", message)

    def post_open(self, what="rdp"):
        body = json.dumps({"what": what}).encode()
        handler = server.Handler.__new__(server.Handler)
        handler.path = "/api/open"
        handler.local_request = lambda: True
        handler.headers = {"Content-Length": str(len(body))}
        handler.rfile = io.BytesIO(body)
        handler.send_json = mock.Mock()
        with mock.patch.multiple(server, LOCAL=False, LINK=None, HOST_OPTS=["HostName=127.0.0.1"]), \
                mock.patch.object(server.frame_telemetry, "diagnostic") as diagnostic:
            handler.do_POST()
        return handler.send_json, diagnostic

    def test_missing_launchers_name_the_program_and_offer_a_next_step(self):
        # Use the real launch helpers. Windows can give no filename with WinError 2.
        for system, what, tool in (
                ("windows", "rdp", "mstsc.exe"), ("windows", "terminal", "cmd.exe"),
                ("windows", "shot", "explorer.exe"), ("windows", "steamlink", "SteamLink.exe"),
                ("mac", "sftp", "osascript"), ("mac", "shots", "open"),
                ("linux", "videos", "xdg-open"), ("linux", "terminal", "xterm"),
                ("linux", "rdp", "remmina"), ("linux", "steamlink", "steamlink")):
            def find(name):
                return "/usr/bin/" + name if name in ("ssh", "sftp", "bash", tool) else None

            with self.subTest(system=system, what=what), platform(system), \
                    mock.patch.object(frame_host, "_spawn", self.real_spawn), \
                    mock.patch.object(frame_host, "which", side_effect=find), \
                    mock.patch.object(frame_host, "check_rdp"), \
                    mock.patch.dict(frame_host.os.environ, {"ProgramFiles": str(self.cache)}), \
                    mock.patch.object(frame_host.os.path, "isfile", return_value=True), \
                    mock.patch.object(server, "shot_local_path", return_value=self.cache / "saved.jpg"), \
                    mock.patch.object(server, "SHOTS_DIR", self.cache), \
                    mock.patch.object(server.frame_clips, "VIDEOS_DIR", self.cache), \
                    mock.patch.object(frame_host.subprocess, "Popen", side_effect=FileNotFoundError()), \
                    mock.patch.object(frame_host.subprocess, "run", side_effect=FileNotFoundError()):
                (self.cache / "saved.jpg").touch()
                reply, diagnostic = self.post_open(what)
                body, status = reply.call_args.args
                self.assertEqual(status, 400, body)
                self.assertIn(tool, body["error"])
                self.assertRegex(body["error"], "(?i)install|restore|repair|check")
                diagnostic.assert_not_called()

    def test_missing_terminal_command_and_local_files(self):
        with platform("windows"), mock.patch.object(frame_host, "which", return_value=None), \
                mock.patch.object(frame_host.subprocess, "Popen") as launch, \
                mock.patch.object(server, "shot_local_path", return_value=self.cache / "missing.jpg"), \
                mock.patch.object(frame_host, "check_rdp"), \
                mock.patch.object(frame_host, "rdp_file", side_effect=FileNotFoundError()):
            for what, status, hint in (("terminal", 400, "ssh"), ("sftp", 400, "sftp"),
                                       ("shot", 404, "Save it again"), ("rdp", 400, "connection file")):
                with self.subTest(what):
                    reply, diagnostic = self.post_open(what)
                    body, code = reply.call_args.args
                    self.assertEqual(code, status, body)
                    self.assertIn(hint, body["error"])
                    diagnostic.assert_not_called()
            launch.assert_not_called()

    def test_missing_folder_or_browser_on_windows(self):
        with platform("windows"), mock.patch.object(server, "SHOTS_DIR", self.cache), \
                mock.patch.object(frame_host.os, "startfile", create=True, side_effect=FileNotFoundError()), \
                mock.patch.object(frame_host.os.path, "isfile", return_value=False):
            for what, hint in (("shots", "File Explorer"), ("steamlink", "browser")):
                with self.subTest(what):
                    reply, diagnostic = self.post_open(what)
                    body, status = reply.call_args.args
                    self.assertEqual(status, 400, body)
                    self.assertIn(hint, body["error"])
                    diagnostic.assert_not_called()

    def test_missing_linux_client_is_actionable_without_diagnostic_or_spawn(self):
        with platform("linux"), mock.patch.object(frame_host, "which", return_value=None):
            reply, diagnostic = self.post_open()
        reply.assert_called_once_with({"error": "No RDP client found: install Remmina or FreeRDP"}, 400)
        diagnostic.assert_not_called()
        self.assertEqual(self.spawned, [])

    def test_linux_client_launch_failure_still_reports_server_error(self):
        for error in (frame_host.HostError("client launch failed"), OSError("client launch failed")):
            with self.subTest(error=type(error).__name__), platform("linux"), \
                    mock.patch.object(frame_host, "which", return_value="/usr/bin/remmina"), \
                    mock.patch.object(frame_host, "_spawn", side_effect=error) as spawn:
                reply, diagnostic = self.post_open()
            self.assertEqual(reply.call_args.args[1], 500)
            self.assertIn("client launch failed", reply.call_args.args[0]["error"])
            diagnostic.assert_called_once()
            spawn.assert_called_once_with(["remmina", "-c", "rdp://steamos@127.0.0.1"])


class PageGoneAway(unittest.TestCase):
    """The report's server log: the page closed while index.html was being sent, and the
    server logged it as a 500, tried to answer anyway, and filed an error diagnostic."""

    def handler(self, path="/", method="GET", body=b""):
        h = server.Handler.__new__(server.Handler)
        h.command, h.path, h.request_version = method, path, "HTTP/1.1"
        h.requestline, h.client_address = f"{method} {path} HTTP/1.1", ("127.0.0.1", 1)
        h.headers = email.message.Message()
        h.headers["Host"] = "127.0.0.1:1"
        if method == "POST":
            h.headers["X-Frame-UI"] = server.UI_KEY
            h.headers["Content-Length"] = str(len(body))
        h.rfile = io.BytesIO(body)
        h.wfile = mock.Mock(write=mock.Mock(side_effect=ConnectionAbortedError(10053, "aborted")))
        h.close_connection = True
        return h

    def test_not_a_server_error(self):
        h = self.handler()
        with mock.patch.object(server.frame_telemetry, "diagnostic") as diagnostic, \
                mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(server.ClientGone):
            h.do_GET()
        diagnostic.assert_not_called()
        self.assertEqual(h.wfile.write.call_count, 1)  # no second, 500 reply

    def test_post_disconnect_is_not_an_error(self):
        body = json.dumps({"what": "anything-else"}).encode()
        h = self.handler("/api/open", "POST", body)
        with mock.patch.multiple(server, LINK=None, LOCAL=False), \
                mock.patch.object(server.frame_telemetry, "diagnostic") as diagnostic, \
                mock.patch.object(sys, "stderr", io.StringIO()), self.assertRaises(server.ClientGone):
            h.do_POST()
        diagnostic.assert_not_called()
        self.assertEqual(h.wfile.write.call_count, 1)

    def test_server_logs_nothing(self):
        srv = server.LoopbackServer.__new__(server.LoopbackServer)
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            try:
                raise server.ClientGone()
            except server.ClientGone:
                srv.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual(err.getvalue(), "")
            try:
                raise RuntimeError("real")
            except RuntimeError:
                srv.handle_error(None, ("127.0.0.1", 1))
        self.assertIn("RuntimeError: real", err.getvalue())


if __name__ == "__main__":
    unittest.main()
