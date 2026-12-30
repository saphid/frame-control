"""Setup-script checks that need no headset: devkit pairing against a stub of Valve's
steamos-devkit-service, the ~/.ssh/config block, and the mDNS output parsers.

Run: python3 -m unittest discover -s tests
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import getpass
import io
import itertools
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_connect as fc  # noqa: E402
import frame_discovery as discovery  # noqa: E402

PUB = "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQC+/x= frame-control@old\n"


class StubDevkit(BaseHTTPRequestHandler):
    """Answers like steamos-devkit-service; `reply` picks the /register outcome."""
    reply = (200, b"Registered\n")
    replies = []  # if set, each /register takes the next one instead of `reply`
    properties = {"txtvers": 1, "login": "steamos", "settings": "{}", "devkit1": ["devkit-1"]}
    bodies = []

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/properties.json":
            self.send_response(200)
            self.send_header("Content-type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(self.properties).encode())
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        StubDevkit.bodies.append((self.path, self.headers["Content-Type"], body))
        code, text = StubDevkit.replies.pop(0) if StubDevkit.replies else self.reply
        self.send_response(code)
        self.send_header("Content-type", "text/plain")
        self.end_headers()
        self.wfile.write(text)


class DevkitPairing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), StubDevkit)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        StubDevkit.reply = (200, b"Registered\n")
        StubDevkit.bodies = []
        StubDevkit.replies = []
        self.said = []
        self._say, fc.say = fc.say, self.said.append

    def tearDown(self):
        fc.say = self._say

    def test_register_body(self):
        body = fc.register_body(PUB, "frame-control@mac")
        self.assertEqual(body, "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQC+/x= frame-control@mac "
                               "900b919520e4cf601998a71eec318fec\n")
        # approve-ssh-key shows split(' ')[2] as the key name.
        self.assertEqual(body.split(" ")[2], "frame-control@mac")
        with self.assertRaises(ValueError):
            fc.register_body("ssh-ed25519 AAAAC3Nz x", "c")

    def test_key_comment_is_one_word(self):
        self.assertEqual(fc.key_comment("Alex's MacBook Pro.local"), "frame-control@Alex-s-MacBook-Pro")
        self.assertEqual(fc.key_comment(""), "frame-control@computer")
        self.assertNotIn(" ", fc.key_comment(" a b\nc "))

    def test_parse_login(self):
        self.assertEqual(fc.parse_login(b'{"login": "steamos", "txtvers": 1}'), "steamos")
        for raw in (b'{"txtvers": 1}', b'{"login": "root"}', b'{"login": "x\\nHost *"}', b'{"login": 5}'):
            self.assertIsNone(fc.parse_login(raw), raw)
        for raw in (b"not json", b"[1]"):
            with self.assertRaises(ValueError):
                fc.parse_login(raw)

    def test_devkit_error(self):
        self.assertEqual(fc.devkit_error(403, b'{"error": "Steam is not running"}\n'), "Steam is not running")
        self.assertEqual(fc.devkit_error(500, b"install-ssh-key:\nboom"), "install-ssh-key:\nboom")
        self.assertEqual(fc.devkit_error(403, b""), "HTTP 403")

    def test_pair_ok(self):
        logins = []
        reason = fc.devkit_pair("127.0.0.1", PUB, "frame-control@test", self.port, logins.append)
        self.assertIsNone(reason)
        self.assertEqual(logins, ["steamos"])
        path, ctype, body = StubDevkit.bodies[0]
        self.assertEqual((path, ctype), ("/register", "text/plain"))
        self.assertEqual(body.decode(), fc.register_body(PUB, "frame-control@test"))
        self.assertTrue(any("Pair new host" in s for s in self.said))

    NOT_PAIRING = (403, b'{"error": "devkit approve-ssh-key: please put the Steam client in pairing mode: '
                        b'Settings -> Developer -> Pair new host"}')

    def test_pair_waits_for_pairing_mode(self):
        # The headset refuses until Steam is on "Pair new host", then prompts.
        StubDevkit.replies = [self.NOT_PAIRING, self.NOT_PAIRING, (200, b"Registered\n")]
        sleep, fc.time.sleep = fc.time.sleep, lambda s: None
        try:
            reason = fc.devkit_pair("127.0.0.1", PUB, "c", self.port)
        finally:
            fc.time.sleep = sleep
        self.assertIsNone(reason)
        self.assertEqual(len(StubDevkit.bodies), 3)

    def test_pair_gives_up_without_pairing_mode(self):
        StubDevkit.reply = self.NOT_PAIRING
        wait, fc.PAIRING_MODE_WAIT = fc.PAIRING_MODE_WAIT, 0
        try:
            reason = fc.devkit_pair("127.0.0.1", PUB, "c", self.port)
        finally:
            fc.PAIRING_MODE_WAIT = wait
        self.assertIn("pairing mode", reason)
        self.assertEqual(len(StubDevkit.bodies), 1)

    def test_pair_refused_falls_back(self):
        StubDevkit.reply = (403, b'{"error": "timeout - Steam did not respond to the pairing request"}')
        logins = []
        reason = fc.devkit_pair("127.0.0.1", PUB, "c", self.port, logins.append)
        self.assertIn("timeout - Steam did not respond", reason)
        # The login is still reported, so the password fallback uses the right user.
        self.assertEqual(logins, ["steamos"])

    def test_pair_without_service_falls_back(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            closed = s.getsockname()[1]
        logins = []
        reason = fc.devkit_pair("127.0.0.1", PUB, "c", closed, logins.append)
        self.assertIn("not reachable", reason)
        self.assertEqual((logins, StubDevkit.bodies), ([], []))

    def test_pair_times_out(self):
        # Accepts the connection but never answers, like a prompt nobody taps.
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            ok, msg = fc.register("127.0.0.1", "x", s.getsockname()[1], timeout=0.5)
        self.assertFalse(ok)
        self.assertIn("no answer", msg)


class ConfigBlock(unittest.TestCase):
    def test_both_keys(self):
        block = fc.config_block("frame.local", 22, "steamos")
        self.assertEqual(block[0], fc.BEGIN)
        self.assertEqual(block[-1], fc.END)
        self.assertIn("  User steamos", block)
        self.assertIn("  Port 22", block)  # else one from further down in the config would apply
        files = [line for line in block if line.startswith("  IdentityFile")]
        self.assertEqual(files, ["  IdentityFile ~/.ssh/id_ed25519_frame", "  IdentityFile ~/.ssh/id_rsa_frame_devkit"])
        self.assertIn("  IdentitiesOnly yes", block)
        self.assertEqual(block[-2], "Host *")
        self.assertIn("  Port 2222", fc.config_block("10.0.0.5", 2222))

    def test_write_config_replaces_block(self):
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR, fc.CONFIG
            fc.SSH_DIR, fc.CONFIG = Path(d), Path(d) / "config"
            try:
                fc.CONFIG.write_text("Host other\n  User me\n", encoding="utf-8")
                fc.write_config("frame.local")
                self.assertEqual(fc.configured_user(), "steamos")
                fc.write_config("10.0.0.5", 22, "deck")
                text = fc.CONFIG.read_text(encoding="utf-8")
                self.assertEqual(fc.configured_user(), "deck")  # not "me" from Host other
                self.assertEqual(fc.configured_host(), "10.0.0.5")
            finally:
                fc.SSH_DIR, fc.CONFIG = saved
        self.assertEqual(text.count(fc.BEGIN), 1)
        self.assertIn("HostName 10.0.0.5", text)
        self.assertIn("User deck", text)
        self.assertNotIn("frame.local", text)
        self.assertTrue(text.endswith("Host other\n  User me\n"))

    def test_retry_still_compares_with_the_initial_block(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config"):
            fc.write_config("192.0.2.1")
            before = fc.managed_block()
            newer = ("\n".join(fc.config_block("192.0.2.72", 2222, "deck")) + "\n").encode()
            with mock.patch.object(fc.frame_host, "make_private", side_effect=lambda tmp: fc.CONFIG.write_bytes(newer)):
                self.assertFalse(fc.write_config("192.0.2.83", instead_of=before))
            self.assertEqual(fc.CONFIG.read_bytes(), newer)

    def test_configured_host_preserves_custom_port_on_reconnect(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR, fc.CONFIG
            fc.SSH_DIR, fc.CONFIG = Path(d), Path(d) / "config"
            try:
                fc.write_config("10.0.0.5", 2222, "deck")
                self.assertEqual(fc.configured_host(), "10.0.0.5:2222")
                seen = []
                with mock.patch.object(fc, "reachable", side_effect=lambda h, p: seen.append((h, p)) or (h, p) == ("10.0.0.5", 2222)), \
                        mock.patch.object(fc, "say"):
                    self.assertEqual(fc.pick_host(None), ("10.0.0.5", 2222))
                self.assertEqual(seen, [("10.0.0.5", 2222)])
            finally:
                fc.SSH_DIR, fc.CONFIG = saved

    def test_a_guessed_name_must_be_a_steamos_devkit_not_any_ssh_server(self):
        # #922: on a domain network whose DNS answers every name, "frame" reached a reverse-proxy
        # VM with SSH open, and the setup paired with it as if it were the headset.
        from unittest import mock

        def answers(body):
            def opener(url, timeout=None):
                if body is None:
                    raise ConnectionRefusedError(111, "refused")
                return io.BytesIO(body)
            return mock.patch.object(fc._opener, "open", side_effect=opener)

        said = []
        with mock.patch.object(fc, "configured_host", return_value=None), \
                mock.patch.object(fc, "reachable", return_value=True), \
                mock.patch.object(fc, "port_open", return_value=True), \
                mock.patch.object(discovery, "discover_devkit", return_value=[]), \
                mock.patch.object(fc, "resolved_ips", return_value=["192.168.1.60"]), \
                mock.patch.object(fc, "say", side_effect=said.append):
            # Nothing on the devkit port, some other JSON service there, or a reply too deeply
            # nested to read: none of them is a Frame, and setup carries on to mDNS.
            for body in (None, b"{}", b'{"error": "not found"}', b"[]", b"[" * 30000 + b"]" * 30000):
                with self.subTest(body=body[:20] if body else body), answers(body):
                    said.clear()
                    self.assertIsNone(fc.pick_host(None))
                    self.assertTrue(any("no SteamOS devkit service there" in line for line in said), said)
                    self.assertTrue(any("asking mDNS" in line for line in said), said)
            with answers(None):
                # What was typed, or set up before, is still taken on SSH alone.
                self.assertEqual(fc.pick_host("192.168.1.169"), ("192.168.1.169", 22))
                with mock.patch.object(fc, "configured_host", return_value="10.0.0.5"):
                    self.assertEqual(fc.pick_host(None), ("10.0.0.5", 22))
            for login in (b'{"login": "steamos"}', b'{"login": "root"}'):  # root: several users, still a devkit
                with self.subTest(login=login), answers(login):
                    self.assertEqual(fc.pick_host(None), (fc.FRAME_ALIAS + ".local", 22))

    def test_pick_host_rejects_out_of_range_ports_without_crashing(self):
        from unittest import mock
        said = []
        with mock.patch.object(fc, "say", side_effect=said.append):
            for bad in ("127.0.0.1:0", "127.0.0.1:65536", "127.0.0.1:99999"):
                self.assertIsNone(fc.pick_host(bad), bad)
        self.assertEqual(len(said), 3)
        self.assertTrue(all("1-65535" in line for line in said))

    def test_write_config_cleans_tmp_file_on_oserror(self):
        import errno
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR, fc.CONFIG
            fc.SSH_DIR, fc.CONFIG = Path(d), Path(d) / "config"
            try:
                with mock.patch.object(fc.os, "replace", side_effect=OSError(errno.ENOSPC, "no space")):
                    with self.assertRaises(OSError):
                        fc.write_config("10.0.0.5", 22, "steamos")
                leftovers = [p.name for p in Path(d).iterdir() if ".tmp" in p.name]
                self.assertEqual(leftovers, [])
            finally:
                fc.SSH_DIR, fc.CONFIG = saved


class MdnsParsers(unittest.TestCase):
    def test_dns_sd(self):
        browse = ("Browsing for _steamos-devkit._tcp\n"
                  "Timestamp     A/R    Flags  if Domain               Service Type         Instance Name\n"
                  "19:34:35.419  Add        3  15 local.               _steamos-devkit._tcp. frame\n"
                  "19:34:35.611  Add        2   1 local.               _steamos-devkit._tcp. frame\n"
                  "19:34:35.700  Add        2  15 local.               _steamos-devkit._tcp. My Frame\n"
                  "19:34:36.000  Rmv        0  15 local.               _steamos-devkit._tcp. gone\n")
        self.assertEqual(fc.parse_dns_sd_browse(browse), ["frame", "My Frame"])
        resolve = ("Lookup frame._steamos-devkit._tcp.local.\n"
                   "19:34:44.601  frame._steamos-devkit._tcp.local. can be reached at frame.local.:32000 (interface 15)\n")
        self.assertEqual(fc.parse_dns_sd_resolve(resolve), "frame.local")
        self.assertIsNone(fc.parse_dns_sd_resolve("Lookup frame\n"))

    def test_avahi(self):
        out = ('+;wlan0;IPv4;frame;_steamos-devkit._tcp;local\n'
               '=;wlan0;IPv6;frame;_steamos-devkit._tcp;local;frame.local;fe80::1;32000;"login=steamos"\n'
               '=;wlan0;IPv4;frame;_steamos-devkit._tcp;local;frame.local;192.168.1.50;32000;"login=steamos"\n')
        self.assertEqual(fc.parse_avahi(out), ["frame.local", "192.168.1.50"])


class Hardening(unittest.TestCase):
    def test_http_exception_and_corrupt_pub_fall_back_cleanly(self):
        import http.client
        from unittest import mock

        with mock.patch.object(fc._opener, "open", side_effect=http.client.BadStatusLine("bad")):
            ok, msg = fc.register("127.0.0.1", "body", 32000)
            self.assertFalse(ok)
            self.assertIn("no answer", msg)
            reason = fc.devkit_pair("127.0.0.1", PUB, "frame-control@test", 32000)
            self.assertIn("not reachable", reason)

        with mock.patch.object(fc, "fetch_login", return_value="steamos"), \
             mock.patch.object(fc, "say"):
            reason = fc.devkit_pair("127.0.0.1", "ssh-ed25519 AAAA bad", "frame-control@test", 32000)
            self.assertIn("ssh-rsa", reason)

    def test_ipv6_zone_escaped_in_devkit_url_and_ssh_config_round_trip(self):
        self.assertEqual(fc.devkit_url("fe80::1%en0", 32000, "/register"),
                         "http://[fe80::1%25en0]:32000/register")
        block = fc.config_block("fe80::1%en0", 22, "steamos")
        self.assertIn("  HostName fe80::1%%en0", block)
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR, fc.CONFIG
            fc.SSH_DIR, fc.CONFIG = Path(d), Path(d) / "config"
            try:
                fc.write_config("fe80::1%en0", 22, "steamos")
                self.assertEqual(fc.configured_host(), "fe80::1%en0")
            finally:
                fc.SSH_DIR, fc.CONFIG = saved

    def test_split_port_guards_non_ascii_digits_and_empty_host(self):
        self.assertEqual(fc.split_port("frame:²"), ("frame:²", 22))
        self.assertEqual(fc.split_port(":22"), (":22", 22))
        self.assertEqual(fc.split_port("10.0.0.5:2222"), ("10.0.0.5", 2222))

    def test_key_login_works_bounds_timeout_and_handles_ssh_errors(self):
        import subprocess
        from unittest import mock

        captured = {}

        def fake_run(cmd, **kwargs):
            captured.update(kwargs, cmd=cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch.object(fc.frame_host, "run_ssh", side_effect=fake_run):
            self.assertTrue(fc.key_login_works("fe80::1%en0", 2222, "deck"))
        self.assertIsNotNone(captured.get("timeout"))
        # Its options give what the alias's block will, whatever else ~/.ssh/config has.
        if shutil.which("ssh"):
            with tempfile.TemporaryDirectory() as d:
                rest = "Host frame\n  HostName 10.0.0.9\n  Port 2299\n  User other\n  Compression yes\n"
                blocks = {"options": rest, "block": "\n".join(fc.config_block("fe80::1%en0", 2222, "deck")) + "\n" + rest}
                said = {}
                for what, text in blocks.items():
                    (Path(d) / what).write_text(text, encoding="utf-8")
                    args = captured["cmd"][1:-1] if what == "options" else ["frame"]
                    out = subprocess.run(["ssh", "-F", str(Path(d) / what), "-G", *args], capture_output=True, text=True, check=True).stdout
                    said[what] = {line for line in out.splitlines() if line.split()[0] in ("hostname", "port", "user", "identitiesonly", "compression")}
                self.assertEqual(said["options"], said["block"])
                self.assertIn("port 2222", said["options"])

        with mock.patch.object(fc.frame_host, "run_ssh", side_effect=subprocess.TimeoutExpired("ssh", 15)):
            self.assertFalse(fc.key_login_works("192.168.1.60", 22, "steamos"))
        with mock.patch.object(fc.frame_host, "run_ssh", side_effect=FileNotFoundError("ssh")):
            self.assertFalse(fc.key_login_works("192.168.1.60", 22, "steamos"))


class MacOSParityAndRecovery(unittest.TestCase):
    def test_discover_devkit_uses_macos_dns_sd_fallback_when_path_is_minimal(self):
        from unittest import mock
        browse = ("19:34:35.419  Add        3  15 local.               _steamos-devkit._tcp. frame\n")
        resolve = ("19:34:44.601  frame._steamos-devkit._tcp.local. can be reached at frame.local.:32000 (interface 15)\n")
        seen = []

        def fake_run_for(args, secs):
            seen.append(args)
            return browse if "-B" in args else resolve

        with mock.patch.object(fc.shutil, "which", return_value=None), \
             mock.patch.object(fc.frame_host, "MAC", True), \
             mock.patch.object(fc.os, "access", return_value=True), \
             mock.patch.object(fc, "run_for", side_effect=fake_run_for):
            self.assertEqual(fc.discover_devkit(), ["frame.local"])
        self.assertEqual(seen[0][0], "/usr/bin/dns-sd")
        self.assertEqual(seen[1][0], "/usr/bin/dns-sd")

    def test_config_lock_acquires_and_releases_posix_lock(self):
        from unittest import mock
        if fc.os.name == "nt":
            self.skipTest("POSIX fcntl lock test")
        import fcntl
        calls = []
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR
            fc.SSH_DIR = Path(d)
            try:
                with mock.patch.object(fcntl, "lockf", side_effect=lambda fh, op: calls.append(op)):
                    with fc.config_lock():
                        pass
            finally:
                fc.SSH_DIR = saved
        self.assertEqual(calls, [fcntl.LOCK_EX | fcntl.LOCK_NB, fcntl.LOCK_UN])

    def test_interactive_ip_retry_and_macos_local_network_hint(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            saved = fc.SSH_DIR, fc.CONFIG, fc.KEY, fc.DEVKIT_KEY, fc.FRAME_ALIAS, fc.BEGIN, fc.END
            fc.SSH_DIR = Path(d)
            fc.CONFIG = Path(d) / "config"
            fc.KEY = Path(d) / "id_ed25519_frame"
            fc.DEVKIT_KEY = Path(d) / "id_rsa_frame_devkit"
            said = []
            try:
                # 1. Invalid / unreachable retry then valid IP reaches setup and succeeds.
                picks = [None, None, ("192.168.1.42", 22)]
                with mock.patch.object(fc, "pick_host", side_effect=picks) as pick, \
                     mock.patch.object(fc.frame_host, "MAC", True), \
                     mock.patch.object(fc, "say", side_effect=said.append), \
                     mock.patch("builtins.input", side_effect=["192.168.1.99", " 192.168.1.42 "]), \
                     mock.patch.object(fc, "make_key"), \
                     mock.patch.object(fc, "key_login_works", return_value=True):
                    rc = fc.main(["--alias", "frame-mac"])
                self.assertEqual(rc, 0)
                self.assertEqual([c.args[0] for c in pick.call_args_list], [None, "192.168.1.99", "192.168.1.42"])
                self.assertTrue(any("Local Network" in line for line in said))
                self.assertIn("HostName 192.168.1.42", fc.CONFIG.read_text(encoding="utf-8"))

                # 2. KeyboardInterrupt / empty input exits 1 cleanly without traceback.
                for exc_or_val in (KeyboardInterrupt(), EOFError(), "   "):
                    side = exc_or_val if isinstance(exc_or_val, BaseException) else [exc_or_val]
                    with mock.patch.object(fc, "pick_host", return_value=None), \
                         mock.patch.object(fc, "say"), \
                         mock.patch("builtins.input", side_effect=side):
                        self.assertEqual(fc.main([]), 1)
            finally:
                fc.SSH_DIR, fc.CONFIG, fc.KEY, fc.DEVKIT_KEY, fc.FRAME_ALIAS, fc.BEGIN, fc.END = saved

    def test_connect_sh_prompts_for_ip_and_avoids_broken_relative_command(self):
        import shutil
        import subprocess
        script = ROOT / "scripts" / "connect.sh"
        bash = shutil.which("bash")
        if bash:
            chk = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(chk.returncode, 0, chk.stderr)
        zsh = shutil.which("zsh")
        if not zsh:
            self.skipTest("needs zsh to execute connect.sh")
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            for tool in ("nc", "ssh", "dns-sd", "python3", "curl"):
                stub = bindir / tool
                stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
                stub.chmod(0o755)
            env = {**os.environ, "HOME": tmp, "PATH": f"{bindir}:{os.environ.get('PATH', '')}"}
            res = subprocess.run([zsh, str(script)], input="bad host!\n\n", capture_output=True, text=True,
                                 env=env, timeout=15)
            self.assertEqual(res.returncode, 1)
            self.assertIn("Type the Frame's IP address", res.stderr)
            self.assertIn("isn't a host name or IP address", res.stderr)
            self.assertNotIn("scripts/connect.sh 192.168.x.y", res.stderr)

    def run_connect_sh(self, stubs, config=None, answer="\n", args=(), mode=0o600, look=False, home=None):
        """connect.sh with every tool that finds or reaches a headset replaced, and config as the
        SSH config. -> (the address it chose or None, stderr). self.logins_made has the ssh and
        ssh-copy-id calls that would log in, self.config the SSH config afterwards."""
        import re
        import shutil
        import subprocess
        zsh = shutil.which("zsh")
        if not zsh:
            self.skipTest("needs zsh to execute connect.sh")
        with tempfile.TemporaryDirectory(prefix=home) as tmp:
            bindir = Path(tmp) / "bin"
            bindir.mkdir()
            defaults = dict.fromkeys(("nc", "ssh", "dns-sd", "python3", "curl", "ssh-keyscan", "ssh-copy-id"), "exit 1")
            for tool, body in {**defaults, "ssh-keygen": "exit 1", **stubs}.items():
                log = f'case " $* " in *" -G "*) ;; *) echo "{tool} $*" >> "$HOME/logins";; esac\n' if tool in ("ssh", "ssh-copy-id") else ""
                if tool == "ssh" and '" -G "' not in body:  # whether ssh knows a login's options: this one does
                    log += 'case " $* " in " -G "*) ;; *" -G "*) exit 0;; esac\n'
                if look and tool == "ssh":  # the config's mode at the first login
                    log += 'case " $* " in *" -G "*) ;; *) [ -e "$HOME/mode" ] || python - "$HOME/.ssh/config" > "$HOME/mode" <<P\nimport os,sys; print(os.stat(sys.argv[1]).st_mode & 0o777)\nP\n;; esac\n'.replace("python -", f"{sys.executable} -I -")
                if log:  # the keys that this login may meet
                    log += """for a in "$@"; do case "$a" in *UserKnownHostsFile=*) f=${a#*=}; f=${f#?}; cat "${f%?}" >> "$HOME/trusted";; esac; done\n"""
                (bindir / tool).write_text(f"#!/bin/sh\n{log}{body}\n", encoding="utf-8")
                (bindir / tool).chmod(0o755)
            ssh_config = Path(tmp) / ".ssh" / "config"
            if config:
                ssh_config.parent.mkdir()
                ssh_config.write_text(config, encoding="utf-8")
                ssh_config.chmod(mode)
            (Path(tmp) / "tmp").mkdir()
            env = {**os.environ, "HOME": tmp, "FRAME_ALIAS": "frame", "TMPDIR": f"{tmp}/tmp",
                   "PATH": f"{bindir}:{os.environ.get('PATH', '')}"}
            res = subprocess.run([zsh, str(ROOT / "scripts" / "connect.sh"), *args], input=answer, capture_output=True,
                                 text=True, env=env, timeout=60)
            self.said, self.code = res.stdout, res.returncode
            self.mode_at_login = int((Path(tmp) / "mode").read_text(encoding="utf-8")) if look else None
            logins = Path(tmp) / "logins"
            self.logins_made = logins.read_text(encoding="utf-8").splitlines() if logins.exists() else []
            trusted = Path(tmp) / "trusted"
            self.trusted = trusted.read_text(encoding="utf-8").splitlines() if trusted.exists() else []
            self.left_over = [p.name for p in (Path(tmp) / "tmp").iterdir()]
            self.config = ssh_config.read_text(encoding="utf-8") if ssh_config.exists() else None
            found = re.search(r"found: (\S+)", res.stdout)
            return found and found.group(1), res.stderr

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_how_to_remove_a_key(self):
        """It names the lines, the last one first, so that the numbers stay right. The same from both scripts."""
        key, real = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh", shutil.which("ssh-keygen")
        out, change = "take '192.168.1.60' out of line {}, which is for other names too", "change line {}, which is for other names too, so that it no longer matches '192.168.1.60'"
        for host, lines, expected in (
                ("192.168.1.60", f"192.168.1.60 {key}\n", "delete line 1"), ("192.168.1.60", f"nas {key}\n192.168.1.60 {key} mine\n", "delete line 2"),
                ("Frame.Local", f"nas {key}\nframe.local {key}\n", "delete line 2"), ("192.168.1.60", f"@revoked * {key}\n192.168.1.60 {key}\n", "delete line 2"),
                ("192.168.1.60", f"nas,192.168.1.60 {key}\n", out.format(1)), ("192.168.1.60", f"# x\n192.168.1.* {key}\n", change.format(2)),
                ("192.168.1.60", f"nas,192.168.1.60 {key}\nx {key}\n192.168.1.60 {key}\n", f"delete line 3, then {out.format(1)}"),
                ("192.168.1.60", f"192.168.1.60 {key}\nx {key}\n192.168.1.60,tv {key}\n", f"{out.format(3)}, then delete line 1")):
            for hashed in (False, True) if expected.startswith("delete") and "@" not in lines and "then" not in expected else (False,):
                with self.subTest(lines=lines, hashed=hashed), tempfile.TemporaryDirectory() as d, mock.patch.object(fc, "SSH_DIR", Path(d)):
                    known = Path(d) / "known_hosts"
                    known.write_text(lines, encoding="utf-8")
                    if hashed:
                        subprocess.run([real, "-q", "-H", "-f", str(known)], capture_output=True, check=True)
                    self.assertEqual(fc.how_to_remove(host, 22), f"in {known}, {expected}")
                    if shutil.which("zsh"):
                        _, err = self.run_connect_sh({"nc": 'case "$*" in *" 22") exit 0;; esac; exit 1', "ssh-keygen": f'[ "$1" = -F ] && exec {real} "$@" -f {known}; exit 0'}, answer="y\n", args=(host,))
                        self.assertIn(f"Remove the old one: in ~/.ssh/known_hosts, {expected}. Then run this again.", err)
        for script in ("ui/frame_connect.py", "scripts/connect.sh"):  # it replaces the user's backup, and a link by a file
            self.assertNotRegex((ROOT / script).read_text(encoding="utf-8"), r"ssh-keygen -R '?[$\[{\"]")

    def test_connect_sh_takes_sshs_port_only_for_an_address_that_was_typed(self):
        """One that it found itself has just answered on 22. The alias's own port counts, also if its name is all there is."""
        named = "debug1: ~/.ssh/config line 1: Applying options for frame"
        for args, answers, alias_port, entry, shown in (
                ((), "frame.local", 2222, "", "frame.local"), ((), "frame", 2222, "", "frame"), ((), "frame", 2200, "", "frame port 2200"), ((), "frame", 2222, named, "frame port 2222"),
                (("192.168.1.50",), "192.168.1.50", 2222, "", "192.168.1.50 port 2222"), (("frame",), "frame", 2222, "", "frame port 2222")):
            with self.subTest(args=args, answers=answers, alias_port=alias_port, entry=entry):
                self.run_connect_sh({"nc": f'case " $* " in *" {answers} 22 "*) exit 0;; esac; exit 1', "ssh-keygen": "exit 0", "ssh":
                                     f'case " $* " in *" -G "*) for a; do :; done; echo "hostname $a"; [ "$a" = frame ] && echo "port {alias_port}" || echo "port 2222"\n'
                                     f'echo "debug1: Applying options for *" >&2; [ "$a" != frame ] || echo "{entry}" >&2;; esac; exit 0'}, args=args)
                self.assertIn(f"found: {shown}\n", self.said)
                self.assertIn(f"  HostName {answers}\n  Port {shown.partition(' port ')[2] or 22}\n", self.config)

    def test_connect_sh_runs_the_python_setup(self):
        """If there is a Python for it: the same address, alias and user, and nothing of its own but --harden, after a setup that worked."""
        python = """case "$1" in -c) exit 0;; esac; echo "$FRAME_USER: ${@#*/ui/}"; exit %d"""
        for args, code, hardens in (((), 0, False), (("192.168.1.50",), 0, False), (("192.168.1.50", "--harden"), 0, True), (("--harden",), 1, False), ((), 2, False)):
            with self.subTest(args=args, code=code), mock.patch.dict(os.environ, {"FRAME_USER": "deck"}):
                self.run_connect_sh({"python3": python % code, "ssh": "exit 0"}, self.HAND, args=args)
                typed = [arg for arg in args if arg[0] != "-"]
                self.assertEqual(self.said.splitlines()[0], " ".join(["deck:", "frame_connect.py --alias frame", *typed]))
                self.assertEqual((self.code, self.config, bool(self.logins_made)), (code, self.HAND, hardens))
                self.assertTrue(all(" -o UpdateHostKeys=no " in line for line in self.logins_made if line.startswith("ssh ")), self.logins_made)  # known_hosts is only added to
        # A Python that's too old, which is what it's asked first: this script does it by itself.
        old = 'case "$*" in *version_info*) exit 1;; esac; echo "ran: $*"'
        self.run_connect_sh({**self.SHELL_FRAME, "python3": old, "ssh-keygen": "exit 0", "ssh": "exit 0"}, args=("192.168.1.50",))
        self.assertNotIn("ran:", self.said)
        self.assertIn("key login already works", self.said)
        self.run_connect_sh({"python3": python % 0}, args=("--alias", "frame-2", "192.168.1.50"))
        self.assertEqual((self.code, self.said), (2, ""))  # not an option of this script

    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_connect_sh_in_a_home_folder_with_spaces(self):
        """The saved entry is one that ssh can read. If it can't, the config stays as it was, and it doesn't say that it's done."""
        real = f'case " $* " in *" -G "*) exec {shlex.quote(shutil.which("ssh"))} -F "$HOME/.ssh/config" "$@";; esac; exit 0'
        self.run_connect_sh({**self.SHELL_FRAME, "ssh-keygen": "exit 0", "ssh": real}, self.HAND, args=("192.168.1.50",), home="two words ")
        self.assertEqual((self.code, "Done." in self.said), (0, True), self.said)
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "config").write_text(self.config, encoding="utf-8")
            r = subprocess.run(["ssh", "-F", f"{d}/config", "-G", "frame"], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([line.split(" ", 1)[1] for line in r.stdout.splitlines() if line.startswith("identityfile")], ["~/.ssh/id_ed25519_frame", "~/.ssh/id_rsa_frame_devkit"])
        for where in ("$2 line 6: ", "$2: line 6: ", ""):  # ssh has two ways to say where
            cant = f'case " $* " in " -F "*" -G "*) echo "{where}no such setting" >&2; exit 255;; esac; exit 0'
            _, err = self.run_connect_sh({**self.SHELL_FRAME, "ssh-keygen": "exit 0", "ssh": cant}, self.HAND, args=("192.168.1.50",))
            self.assertEqual((self.code, self.config, "Done." in self.said), (1, self.HAND, False))
            self.assertIn("config with the new entry, so it's as it was: no such setting\n", err)

    SHELL_FRAME = {"nc": 'case "$*" in *"192.168.1.50 22") exit 0;; esac; exit 1'}
    # What the shell sees without Python: a headset whose name answers, in Developer Mode.
    ANNOUNCED = {
        "dns-sd": 'case "$1" in\n'
                  '-B) echo "1:0 Add 3 15 local. _steamos-devkit._tcp. my frame";;\n'
                  '-L) echo "1:0 my frame._steamos-devkit._tcp.local. can be reached at myframe.local.:32000 (interface 15)";;\nesac',
        "nc": 'case "$*" in *"myframe.local 22") exit 0;; esac; exit 1',
    }

    def test_connect_sh_without_python_looks_as_it_always_did(self):
        """Names and the headset's own announcement. SSH alone is enough: port 32000 may be blocked."""
        self.assertEqual(self.run_connect_sh(self.ANNOUNCED)[0], "myframe.local")
        everything = {**self.ANNOUNCED, "nc": "exit 0"}
        self.assertEqual(self.run_connect_sh(everything)[0], "frame.local")
        self.assertEqual(self.run_connect_sh({**everything, "ssh": '[ "$1" = -G ] && echo "hostname 192.168.1.50"; exit 1'})[0], "192.168.1.50")

    def test_connect_sh_goes_by_sshs_own_rules(self):
        """Every login: a first-seen key is trusted, a changed one isn't, and a shared connection isn't used. After a failure, it
        says how to remove an old key. ssh-keygen also lists lines for certificates and revoked keys."""
        for listed, known in (("exit 1", False), ("echo '192.168.1.50 ssh-ed25519 AAAA'", True), ("echo '# Host found: line 1'; echo '@cert-authority * ssh-ed25519 AAAA'", False),
                              ("echo '@revoked * ssh-ed25519 BBBB'; echo '192.168.1.50 ssh-ed25519 AAAA'", True)):
            with self.subTest(listed):
                _, err = self.run_connect_sh({**self.SHELL_FRAME, "ssh-keygen": f'[ "$1" = -F ] || exit 0; {listed}'}, answer="y\n", args=("192.168.1.50",))
                self.assertEqual(len(self.logins_made), 3, self.logins_made)
                for line in self.logins_made:
                    self.assertIn(" HostName=192.168.1.50 ", line)
                    self.assertIn(" -o Port=22 ", line)
                    self.assertIn(" -o ControlPath=none -o UpdateHostKeys=no -o StrictHostKeyChecking=accept-new ", line)
                self.assertEqual("Remove the old one: in ~/.ssh/known_hosts, " in err, known)

    BLOCK = "# >>> steam-frame (frame) >>>\nHost frame\n  HostName 192.168.1.40\n{}  User deck\nHost *\n# <<< steam-frame (frame) <<<\n"
    HAND = "Host nas\n  HostName 192.168.1.9\n"

    def test_connect_sh_asks_before_the_password(self):
        """As the Python setup does: only a yes goes on, and only a login that works is saved."""
        tools = {**self.SHELL_FRAME, "ssh-keygen": "exit 0"}
        for config, answer in itertools.product((None, self.HAND, self.BLOCK.format("") + self.HAND), ("\n", "", "sure\n", "YES\n")):
            for typed in (True, False) if answer == "YES\n" else (True,):
                with self.subTest(config=config, answer=answer, typed=typed):
                    user = "deck" if config and "deck" in config else "steamos"
                    here = {} if typed else {"ssh": '[ "$1" = -G ] && echo "hostname 192.168.1.50"; exit 1'}
                    found, err = self.run_connect_sh({**tools, **here}, config, answer=answer, args=("192.168.1.50",) if typed else ())
                    self.assertEqual(found, "192.168.1.50", err)
                    self.assertIn(f"Send the Developer Mode password to {user} at 192.168.1.50? Only if that's your Frame [y/N]: ", self.said)
                    copies = [line for line in self.logins_made if line.startswith("ssh-copy-id")]
                    self.assertEqual([line.split()[-1] for line in copies], [f"{user}@192.168.1.50"] * (answer == "YES\n"))
                    self.assertEqual(self.config, config)

    def test_connect_sh_keeps_what_the_app_saved_meanwhile(self):
        """In the wizard, say, while this waited for a login: another address, or only another user."""
        for newer in (self.BLOCK.format("  Port 2222\n").replace(".40", ".60"), self.BLOCK.format("").replace("deck", "other")):
            for works in (True, False):
                with self.subTest(newer=newer, works=works):
                    login = f"""[ "$1" = -G ] && exit 1; printf '%s' '{newer}{self.HAND}' > "$HOME/.ssh/config"; exit {int(not works)}"""
                    _, err = self.run_connect_sh({**self.SHELL_FRAME, "ssh-keygen": "exit 0", "ssh": login}, self.BLOCK.format("") + self.HAND,
                                                 answer="y\n", args=("192.168.1.50",))
                    self.assertEqual(self.config, newer + self.HAND, err)
                    if works:
                        self.assertIn("so that one was kept: " + ("deck at 192.168.1.60" if "Port" in newer else "other at 192.168.1.40"), err)
                    self.assertNotIn("Done.", self.said)

    def test_connect_sh_always_names_the_port(self):
        """22 for a new address, unless ssh takes another one for it. Only a login that works is saved."""
        for config in (self.BLOCK.format("  Port 2222\n"), self.BLOCK.format(""), "Host frame\n  Port 2222\n", None):
            for works in (True, False):
                with self.subTest(config=config, works=works):
                    self.run_connect_sh({**self.SHELL_FRAME, "ssh-keygen": "exit 0", "ssh": f'[ "$1" != -G ] || exit 1; exit {int(not works)}'}, config,
                                        answer="y\n", args=("192.168.1.50",))
                    self.assertEqual([" Port=22 " in line for line in self.logins_made], [True] * (1 if works else 3), self.logins_made)
                    if not works:
                        self.assertEqual(self.config, config)
                        continue
                    ours = self.config[self.config.index("# >>>"):self.config.index("# <<<")]
                    self.assertIn("  HostName 192.168.1.50\n  Port 22\n", ours)

    def logins(self):
        """Both commands that log in to a Frame that the app knows, as ssh gets them: [(which, its arguments)]."""
        keys, out = [("ssh-ed25519", "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh")], []
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key", say=mock.Mock()), \
                mock.patch("builtins.input", return_value="y"), mock.patch.object(fc.frame_host, "run_ssh", return_value=mock.Mock(returncode=0)) as check, \
                mock.patch.object(fc.subprocess, "run", return_value=mock.Mock(returncode=0)) as password:
            (Path(d) / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")
            fc.send_password("192.168.1.50", 22, "deck", keys)
            out += [("python, key", check.call_args.args[0][1:-1]), ("python, password", password.call_args.args[0][1:-1])]
        return out

    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_ssh_takes_over_every_option_the_login_depends_on(self):
        """Read back from ssh itself, against a config that says the opposite. And one that's misspelled, or that an old
        ssh doesn't have, isn't skipped: ssh won't start."""
        config = ("Host *\n  HostName 192.0.2.1\n  Port 2222\n  User nobody\n  IdentitiesOnly no\n  ControlPath /tmp/shared-%h\n  StrictHostKeyChecking no\n"
                  "  UserKnownHostsFile /dev/null\n  GlobalKnownHostsFile /etc/other\n  HostKeyAlias other\n  VerifyHostKeyDNS yes\n  NoHostAuthenticationForLocalhost yes\n"
                  "  PubkeyAuthentication yes\n  BatchMode no\n  ConnectTimeout 99\n  UpdateHostKeys yes\n  IgnoreUnknown *\n  NoHostAuthenticationForProxyCommand yes\n  GSSAPIKeyExchange yes\n  KnownHostsCommand /bin/echo %H\n")
        needed = {"hostname", "controlpath", "stricthostkeychecking", "userknownhostsfile", "globalknownhostsfile", "hostkeyalias", "verifyhostkeydns", "nohostauthenticationforlocalhost"}
        same = {"yes": ("yes", "true"), "no": ("no", "false")}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config"
            path.write_text(config, encoding="utf-8")

            def ask(args):
                return subprocess.run(["ssh", "-F", str(path), "-G", *args], capture_output=True, text=True)
            for which, args in self.logins():
                given = [(a[2:] if a[:2] == "-o" else a).split("=", 1) for a in args if "=" in a]
                skippable = [name for name, _ in given][[name for name, _ in given].index("IgnoreUnknown"):]
                self.assertEqual(skippable, ["IgnoreUnknown", "UpdateHostKeys", "KnownHostsCommand", "NoHostAuthenticationForProxyCommand", "GSSAPIKeyExchange"], which)
                said = dict(line.split(" ", 1) for line in ask(args).stdout.splitlines() if " " in line)
                self.assertLessEqual(needed, {name.lower() for name, _ in given}, which)
                for name, value in given[:-5]:
                    with self.subTest(which, option=name):
                        self.assertIn(said.get(name.lower(), "none"), same.get(value, (value.strip('"'),)))
                        typo = [a.replace(f"{name}=", f"{name}x=") for a in args]
                        self.assertNotEqual(typo, args)
                        self.assertNotEqual(ask(typo).returncode, 0)
                self.assertEqual((said["port"], said.get("knownhostscommand", "none"), said["updatehostkeys"] in ("no", "false")), ("22", "none", True), which)
                for name in ("nohostauthenticationforproxycommand", "gssapikeyexchange"):  # where this ssh has them
                    self.assertIn(said.get(name, "no"), ("no", "false"), which)

    def test_setup_stops_if_ssh_cannot_hold_the_login(self):
        reason = "command-line: line 0: Bad configuration option: hostkeyalias"
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(
                fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key", say=mock.Mock(), make_key=mock.Mock(), hand_written=mock.Mock(return_value=None),
                saved_keys=mock.Mock(return_value=([("ssh-ed25519", "AAAA")], [], "ssh")), pick_host=mock.Mock(return_value=("192.168.1.60", 22)), key_login_works=mock.Mock(), pair_with_devkit=mock.Mock()):
            for answer in (dict(return_value=mock.Mock(returncode=255, stderr=reason + "\n")), dict(side_effect=subprocess.TimeoutExpired("ssh", 10))):
                with mock.patch.object(fc.frame_host, "run_ssh", **answer):
                    self.assertEqual(fc.main([]), 1)
                self.assertIn("so nothing was changed: ", str(fc.say.call_args_list))
            self.assertIn(reason, str(fc.say.call_args_list))
            fc.key_login_works.assert_not_called()
            fc.pair_with_devkit.assert_not_called()
            self.assertFalse(fc.CONFIG.exists())

    def test_connect_sh_repairs_a_config_that_ssh_refuses_before_it_asks_ssh(self):
        """One that others can write to. ssh doesn't read the port from it either, until that right is gone."""
        config = "Host frame\n  HostName 192.168.1.50\n  Port 2222\n"
        ssh = """[ -z "$(find -L "$HOME/.ssh/config" -perm -020 -o -perm -002)" ] || exit 255
                 case " $* " in *" -G "*) echo "hostname 192.168.1.50"; echo "port 2222"; exit 0;; esac"""
        for mode, after in ((0o666, 0o644), (0o620, 0o600), (0o600, 0o600), (0o400, 0o400), (0o644, 0o644)):
            with self.subTest(oct(mode)):
                self.run_connect_sh({**self.SHELL_FRAME, "ssh-keygen": "exit 0", "ssh": ssh, "ssh-copy-id": "exit 1"}, config, args=("192.168.1.50",), mode=mode, look=True)
                self.assertIn("found: 192.168.1.50 port 2222\n", self.said)
                self.assertIn("key login already works", self.said)
                self.assertEqual(self.mode_at_login, after)


FRAME = {"host": "frame.local", "ips": ["192.168.1.50"]}


class FindingTheFrame(unittest.TestCase):
    """docs/finding-the-frame.md, for setup in a terminal."""

    def find(self, services=(), ssh=(), names=None, devkits=(), keys=(), last_ips=(), key_at=(),
             configured=None, port=22):
        """The address setup would use, when SSH answers on `port` at the `ssh` addresses."""
        self.said = []
        names = names or {}
        with mock.patch.object(discovery, "discover_devkit", return_value=list(services)), \
                mock.patch.object(fc, "port_open", side_effect=lambda h, p=22, timeout=3: p == port and h in ssh), \
                mock.patch.object(fc, "resolved_ips", side_effect=lambda h: names.get(h, [] if h[0].isalpha() else [h])), \
                mock.patch.object(fc, "is_devkit", side_effect=lambda h, *a, **k: h in devkits), \
                mock.patch.object(fc, "paired_headset", return_value=(list(keys), list(last_ips), "app")), \
                mock.patch.object(fc, "with_key", side_effect=lambda h, k, p=22: h if p == port and h in key_at else None), \
                mock.patch.object(fc, "configured_host", return_value=configured), \
                mock.patch.object(fc, "say", side_effect=self.said.append):
            found = fc.pick_host(None)
        if found:
            self.assertEqual(found[1], port)
        return found[0] if found else None

    def test_name_fails_but_ip_answers(self):
        self.assertEqual(self.find([FRAME], ssh=["192.168.1.50"]), "192.168.1.50")

    def test_name_is_used_only_where_it_leads_to_the_advertised_ip(self):
        both = ["frame.local", "192.168.1.50"]
        self.assertEqual(self.find([FRAME], both, {"frame.local": ["192.168.1.50"]}), "frame.local")
        elsewhere = {"frame.local": ["10.0.0.9"]}
        self.assertEqual(self.find([FRAME], both, elsewhere, keys=["pin"], key_at=both), "192.168.1.50")
        # A first setup has no key to go by. Pairing decides, and without it the name comes first.
        self.assertEqual(self.find([FRAME], both, elsewhere, devkits=both[1:]), "192.168.1.50")
        self.assertEqual(self.find([FRAME], both, elsewhere), "frame.local")

    def test_a_first_pairing_can_start_with_ssh_off(self):
        ip = "192.168.1.50"
        self.assertEqual(self.find([FRAME], devkits=[ip]), ip)
        self.assertIsNone(self.find([FRAME], devkits=[ip], keys=["pin"], key_at=[ip]))
        self.assertTrue(any("SSH isn't reachable" in line for line in self.said), self.said)
        self.assertEqual(self.find(devkits=["frame.local"]), "frame.local")

    def test_dead_adverts_are_checked_together(self):
        dead = [{"host": None, "ips": [f"10.0.{n}.{i}" for i in range(5)]} for n in range(8)]

        def port_open(host, port=22, timeout=3):
            time.sleep(0 if host == "192.168.1.50" else 0.2)
            return host == "192.168.1.50"
        with mock.patch.object(discovery, "discover_devkit", return_value=[*dead, {"host": None, "ips": ["192.168.1.50"]}]), \
                mock.patch.object(fc, "port_open", side_effect=port_open), mock.patch.object(fc, "say"):
            started = time.monotonic()
            self.assertEqual(fc.advertised_headsets(True), [[("192.168.1.50", 22)]])
            self.assertLess(time.monotonic() - started, 6)  # one after another: 8 s

    def test_a_found_address_is_held_to_the_paired_key(self):
        keys = [("ssh-ed25519", "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh")]
        for address, name in ((("192.168.1.50", 22), "192.168.1.50"), (("Frame.local", 2222), "[frame.local]:2222")):
            with self.subTest(address=address), tempfile.TemporaryDirectory() as d, mock.patch.multiple(
                    fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key", say=mock.Mock(), make_key=mock.Mock(),
                    paired_headset=mock.Mock(return_value=(keys, [], "ssh")), pick_host=mock.Mock(return_value=address), wont_start=mock.Mock(return_value=None), hand_written=mock.Mock(return_value=None),
                    pair_with_devkit=mock.Mock(return_value=("steamos", "off"))), mock.patch("builtins.input", return_value="y"):
                (Path(d) / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")
                logins = []

                def run(args, logins=logins, **_):
                    said = dict(a.split("=", 1) for a in args if a[:1] != "-" and "=" in a and " " not in a.split("=")[0])
                    logins.append((said["StrictHostKeyChecking"], said["GlobalKnownHostsFile"], Path(said["UserKnownHostsFile"].strip('"')).read_text(encoding="utf-8")))
                    return mock.Mock(returncode=255)
                with mock.patch.object(fc.subprocess, "run", side_effect=run), mock.patch.object(fc.frame_host, "run_ssh", side_effect=run):
                    self.assertEqual(fc.main([]), 1)
                self.assertEqual(logins, [("yes", "/dev/null", f"{name} {' '.join(keys[0])}\n")] * 2)  # the key check, then the password
                self.assertEqual(sorted(p.name for p in Path(d).iterdir()), ["key.pub"])  # and nothing was saved

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_the_users_known_hosts_is_only_ever_added_to(self):
        """Other names on a line, comments, ssh-keygen's own backup, a file kept with the user's dotfiles."""
        ours, others = ("ssh-ed25519", "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"), "AAAAC3NzaC1lZDI1NTE5AAAAIGJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJi"
        old = f"192.168.1.50 {' '.join(ours)}\n"
        for what, there, adds, warns in (
                ("nothing for it", old, True, False), ("no newline at the end", old[:-1], True, False), ("no file", None, True, False),
                ("another computer, by several names", f"{old}nas.local,192.168.1.60 ssh-ed25519 {others} my NAS\n# mine\n", False, True),
                ("the same, and the app has no key of its own", f"{old}nas.local,192.168.1.60 ssh-ed25519 {others} my NAS\n# mine\n", False, True),
                ("the Frame", f"{old}192.168.1.60 {' '.join(ours)}\n", False, False)):
            for link in (False, True) if there and os.name != "nt" else (False,):
                with self.subTest(what, link=link), tempfile.TemporaryDirectory() as d, mock.patch.multiple(
                        fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key", say=mock.Mock(), make_key=mock.Mock(),
                        paired_headset=mock.Mock(return_value=([ours], [], "ssh" if "no key of its own" in what else "app")), pick_host=mock.Mock(return_value=("192.168.1.60", 22)),
                        key_login_works=lambda h, p, u, keys: keys is not None):
                    known, real = Path(d) / "known_hosts", Path(d) / ("dotfiles" if link else "known_hosts")
                    if there:
                        real.write_text(there, encoding="utf-8")
                    if link:
                        known.symlink_to(real)
                    (Path(d) / "known_hosts.old").write_text("a backup", encoding="utf-8")
                    stops = "no key of its own" in what
                    self.assertEqual(fc.main([]), int(stops))
                    self.assertEqual(fc.configured_host(), None if stops else "192.168.1.60")
                    added = real.read_text(encoding="utf-8")
                    self.assertTrue(added.startswith(there or ""))
                    self.assertEqual(added[len(there or ""):].strip(), f"192.168.1.60 {' '.join(ours)}" if adds else "")
                    self.assertEqual(any("take '192.168.1.60' out of line 2, which is for other names too" in str(c) for c in fc.say.call_args_list), warns)
                    self.assertEqual(any("Done" in str(c) for c in fc.say.call_args_list), not stops)
                    self.assertEqual((known.is_symlink(), (Path(d) / "known_hosts.old").read_text(encoding="utf-8")), (link, "a backup"))

    def test_terminal_keeps_an_app_save_during_the_first_address_query(self):
        import frame_setup as fs
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": d, "FRAME_CONTROL_DATA_DIR": d}), \
                mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", make_key=mock.Mock(),
                                    pick_host=mock.Mock(return_value=("192.0.2.83", 22)), key_login_works=mock.Mock(return_value=True),
                                    remember=mock.Mock(return_value=True)):
            unrelated = b"Host work\r\n  User me\r\n"
            fc.CONFIG.write_bytes(unrelated)
            saved = []

            def query(config, *args):
                if not saved:
                    fs.write_managed_config(fc.FRAME_ALIAS, "192.0.2.72", 2222, "deck")
                    saved.append(config.read_bytes())
                return mock.Mock(stdout=f"hostname {args[-1]}\nport 22\n", stderr="")

            with mock.patch.object(fc.frame_devices, "ask_ssh", query):
                result = fc.main(["192.0.2.83:22"])
            self.assertIn(unrelated, saved[0])
            self.assertEqual((result, fc.CONFIG.read_bytes()), (1, saved[0]))

    @unittest.skipIf(os.name == "nt", "needs process groups")
    def test_ctrl_c_at_the_password_prompt_saves_nothing(self):
        self.interrupt_setup()

    @unittest.skipUnless(shutil.which("zsh"), "needs zsh")
    def test_ctrl_c_during_validation_removes_both_config_copies(self):
        self.interrupt_setup(validating=True)

    def interrupt_setup(self, validating=False):
        """Send SIGINT to the whole process group while ssh waits."""
        python = ("import sys; sys.path.insert(0, sys.argv[1]); import frame_connect as fc; fc.pick_host = lambda arg: ('192.0.2.60', 22); "
                  "fc.pair_with_devkit = lambda h, p, u, *_: (u, 'off'); sys.exit(fc.main(['192.0.2.60']))")
        zsh = shutil.which("zsh")
        before = self.config_text("192.0.2.40")
        for name, command in (("python", [sys.executable, "-B", "-c", python, str(ROOT / "ui")]), ("connect.sh", zsh and [zsh, str(ROOT / "scripts" / "connect.sh"), "192.0.2.60"])):
            if not command or validating and name == "python":
                continue
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                home, tools = Path(d), Path(d) / "bin"
                tools.mkdir()
                (home / ".ssh").mkdir()
                config = home / ".ssh" / "config"
                config.write_bytes((before.replace("\n", "\r\n") if validating else before).encode())
                if validating:
                    config.chmod(0o400)
                original = config.read_bytes()
                asks = 'touch "$HOME/asking"; exec sleep 30'
                ssh = f'case "$*" in *"-G "*|*BatchMode*) exit 1;; esac; {asks}'
                if validating:
                    ssh = f'[ "$1" = -F ] || exit 0; {asks}'
                for tool, body in {"ssh": ssh, "ssh-copy-id": asks, "ssh-keygen": '[ "$1" = -q ] || exit 1; for f; do :; done; echo "ssh-ed25519 AAAA me" > "$f.pub"',
                                   "nc": 'case "$*" in *" 22") exit 0;; esac; exit 1', "curl": "exit 1", "python3": "exit 1", "dns-sd": "exit 1"}.items():
                    (tools / tool).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
                    (tools / tool).chmod(0o755)
                env = {**os.environ, "HOME": d, "FRAME_CONTROL_SSH_DIR": f"{d}/.ssh", "FRAME_CONTROL_DATA_DIR": f"{d}/data", "PATH": f"{tools}:{os.environ['PATH']}"}
                if validating:
                    env["FRAME_ALIAS"] = "aurora"
                proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, start_new_session=True)
                proc.stdin.write("y\n")
                proc.stdin.flush()
                deadline = time.monotonic() + 30
                while not (home / "asking").exists() and proc.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGINT)
                out, _ = proc.communicate(timeout=20)
                self.assertTrue((home / "asking").exists(), out)
                self.assertIn("Stopped. The SSH alias wasn't changed.", out)
                self.assertNotIn("Check the password", out)
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(config.read_bytes(), original)
                if validating:
                    self.assertEqual((proc.returncode, config.stat().st_mode & 0o777), (130, 0o400))
                    self.assertEqual([p for p in config.parent.glob("config.frame-control.*") if p.suffix != ".lock"], [])

    @staticmethod
    def config_text(host):
        return "\n".join(fc.config_block(host, 2222, "deck")) + "\nHost work\n  User me\n"

    @unittest.skipIf(os.name == "nt", "needs file modes")
    def test_only_a_config_that_ssh_refuses_is_repaired(self):
        """One that others can write to: that right goes, before anything asks ssh, and nothing else changes. Also behind a link."""
        for mode, after in ((0o666, 0o644), (0o620, 0o600), (0o600, 0o600), (0o400, 0o400), (0o644, 0o644)):
            for link in (False, True):
                with self.subTest(oct(mode), link=link), tempfile.TemporaryDirectory() as d, mock.patch.multiple(
                        fc, SSH_DIR=Path(d) / "ssh", CONFIG=Path(d) / "ssh" / "config", say=mock.Mock()), mock.patch("builtins.input", return_value=""):
                    fc.SSH_DIR.mkdir()
                    real = Path(d) / "dotfile" if link else fc.CONFIG
                    real.write_text("Host work\n  User me\n", encoding="utf-8")
                    real.chmod(mode)
                    if link:
                        fc.CONFIG.symlink_to(real)
                    modes = []
                    with mock.patch.object(fc, "address_before", side_effect=lambda: modes.append(real.stat().st_mode & 0o777)), mock.patch.object(fc, "pick_host", return_value=None):
                        self.assertEqual(fc.main([]), 1)
                    self.assertEqual((modes, real.stat().st_mode & 0o777, fc.CONFIG.is_symlink()), ([after], after, link))
                    self.assertEqual(real.read_text(encoding="utf-8"), "Host work\n  User me\n")

    def test_a_custom_ssh_port_survives_an_address_change(self):
        ip = "192.168.1.60"
        for paired in (dict(keys=["pin"], key_at=[ip, "frame.local"]), {}):
            for where in (dict(services=[{"host": None, "ips": [ip]}]),
                          *([dict(last_ips=[ip])] if paired else [])):
                with self.subTest(paired=bool(paired), where=where):
                    self.assertEqual(self.find(**where, **paired, ssh=[ip], devkits=[ip],
                                               configured="192.168.1.50:2222", port=2222), ip)
            self.assertEqual(self.find(**paired, ssh=["frame.local"], devkits=["frame.local"],
                                       configured="192.168.1.50:2222", port=2222), "frame.local")
            # It may be back on the usual port, but a port nobody set up isn't tried.
            self.assertEqual(self.find([{"host": None, "ips": [ip]}], [ip], **paired,
                                       configured="192.168.1.50:2222"), ip)
            self.assertIsNone(self.find([{"host": None, "ips": [ip]}], [ip], **paired,
                                        configured="192.168.1.50", port=2222))

    def test_with_two_ports_open_the_paired_key_decides(self):
        ip = "192.168.1.60"
        with mock.patch.object(discovery, "discover_devkit", return_value=[{"host": None, "ips": [ip]}]), \
                mock.patch.object(fc, "port_open", side_effect=lambda h, p=22, timeout=3: h == ip), \
                mock.patch.object(fc, "is_devkit", side_effect=lambda h, *a, **k: h == ip), \
                mock.patch.object(fc, "resolved_ips", side_effect=lambda h: [] if h[0].isalpha() else [h]), \
                mock.patch.object(fc, "say"), \
                mock.patch.object(fc, "with_key", side_effect=lambda h, k, p=22: h if p == 22 else None) as shown, \
                mock.patch.object(fc, "paired_headset", return_value=(["pin"], [], "ssh")):
            self.assertEqual(fc.find_address("192.168.1.50:2222"), (ip, 22))
            self.assertEqual({c.args[2] for c in shown.call_args_list}, {22, 2222})
            with mock.patch.object(fc, "paired_headset", return_value=([], [], "ssh")):
                self.assertEqual(fc.find_address("192.168.1.50:2222"), (ip, 2222))  # one Frame, not two

    def test_several_headsets_are_the_users_choice(self):
        two = [FRAME, {"host": "frame-2.local", "ips": ["192.168.1.51"]}]
        self.assertIsNone(self.find(two, ssh=["192.168.1.50", "192.168.1.51"]))
        self.assertTrue(any("192.168.1.50, 192.168.1.51" in line for line in self.said), self.said)
        self.assertEqual(self.find(two, ssh=["192.168.1.50", "192.168.1.51"], keys=["pin"],
                                   key_at=["192.168.1.51"]), "192.168.1.51")

    def test_a_first_pairing_starts_where_pairing_answers(self):
        """An address where only SSH answers must not win over the headset, whatever
        frame.local leads to. Neither may an address with only SSH open."""
        old, frame, name = "192.168.1.50", "192.168.1.60", "frame.local"

        def ad(*ips, host=None):
            return {"host": host, "ips": list(ips)}
        announced = {"both in one": [ad(old, frame)], "both in one, by name": [ad(old, frame, host=name)], "two headsets": [ad(old), ad(frame)],
                     "only the old one": [ad(old)], "only the headset": [ad(frame)], "nothing": []}
        for leads_to in (None, old, frame):
            for what, services in announced.items():
                for ssh_too in (True, False):
                    with self.subTest(frame_local=leads_to, announced=what, ssh_too=ssh_too):
                        names = {name: [leads_to]} if leads_to else {}
                        ssh = [old, *([frame] if ssh_too else []), *([name] if leads_to == old or leads_to == frame and ssh_too else [])]
                        found = self.find(services, ssh, names, devkits=[frame, *([name] if leads_to == frame else [])])
                        listed = [ip for service in services for ip in service["ips"]]
                        if frame in listed or leads_to == frame:
                            self.assertIn(found, (frame, name) if leads_to == frame else (frame,))
                        else:  # nothing else is known, so the password question names it
                            self.assertEqual(found, old if old in listed else None)
        # Neither is known to be the headset, or both are: the user says which.
        for devkits in ([], [old, frame]):
            self.assertIsNone(self.find([ad(old), ad(frame)], [old, frame], devkits=devkits))
            self.assertTrue(any(f"more than one Frame may be answering: {old}, {frame}." in line for line in self.said), self.said)

    def test_a_first_pairing_knows_one_headset_from_two(self):
        old, frame, other, name = "192.168.1.50", "192.168.1.60", "192.168.1.70", "frame.local"

        def ad(host, *ips):
            return {"host": host, "ips": list(ips)}
        # announced, what the name leads to, SSH answers at, pairing answers at -> the address, or None: it asks
        cases = {
            "its name only leads to a link-local address": ([ad(name, frame)], ["fe80::1%en0"], [], [name, frame], frame),
            "heard on a second card without an address": ([ad(name, frame), ad(name)], ["fe80::1%en0"], [], [name, frame], frame),
            "the same, no pairing": ([ad(name, frame), ad(name)], ["fe80::1%en0"], [name, frame], [], frame),
            "the same, announced over IPv6 too": ([ad(name, frame, "fd00::60")], ["fe80::1%en0"], [], [name, frame, "fd00::60"], frame),
            "the same, and only the name answers for pairing": ([ad(name, old)], ["fe80::1%en0"], [old], [name], name),
            "its name leads to a link-local address, and there's another": ([ad(name), ad("deck.local", other)], ["fe80::1%en0"], [], [name, other], None),
            "the same, and pairing answers only at the name": ([ad(name), ad("deck.local", other)], ["fe80::1%en0"], [other], [name], name),
            "the same, no pairing at either": ([ad(name), ad("deck.local", other)], ["fe80::1%en0"], [name, other], [], None),
            "two, and heard on a card without an address": ([ad(name), ad(name, frame), ad(name, other)], [frame], [], [name, frame, other], None),
            "only link-local, all there is": ([ad(name)], ["fe80::1%en0"], [], [name], name),
            "its name also leads to an old address": ([ad(None, old)], [frame, old], [old], [name], name),
            "the same, announced twice": ([ad(None, frame), ad("deck.local", frame)], [old, frame], [], [name, frame], name),
            "announced with an old address, no pairing": ([ad(name, old)], [frame], [name, old], [], name),
            "the same, and the old one is off": ([ad(name, old)], [frame], [name], [], name),
            "its name leads to another headset": ([ad(name, frame)], [other], [], [name, frame], None),
            "another headset's name leads there too": ([ad("deck.local", frame)], [other], [], [name, frame], None),
            "two old announcements, no pairing": ([ad(None, old), ad(name, old)], [frame, old], [name, old], [], None),
            "two, one of them only over IPv6": ([ad(name, frame), ad(name, "fd00::60")], [], [], [frame, "fd00::60"], None),
            "two, both only over IPv6": ([ad(name, "fd00:1::50"), ad(name, "fd00:2::60")], [], [], ["fd00:1::50", "fd00:2::60"], None),
            "two, no pairing": ([ad(name, "fd00:1::50"), ad(name, "fd00:2::60")], [], ["fd00:1::50", "fd00:2::60"], [], None),
            "one, on two cards with an address in common": ([ad(name, frame, "fd00::60"), ad(name, "fd00::60")], [frame], [], [name, frame, "fd00::60"], name),
            "an IPv4 and an IPv6 address": ([ad(name, frame, "fd00::60")], [frame], [], [name, frame, "fd00::60"], name),
        }
        for what, (services, leads_to, ssh, devkits, expected) in cases.items():
            for services in (services, services[::-1]):
                with self.subTest(what, services=services):
                    self.assertEqual(self.find(services, ssh, {name: leads_to}, devkits=devkits), expected, self.said)

    def test_a_refused_computer_never_becomes_the_headset(self):
        """The open app imports any new alias it finds in ~/.ssh/config. One that the user refuses isn't written there."""

        import frame_devices as fd
        import frame_link
        frame, deck = "192.168.1.60", "192.168.1.70"
        blobs = {frame: "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh", deck: "AAAAC3NzaC1lZDI1NTE5AAAAIGJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJi"}
        for stopped in ("", EOFError, KeyboardInterrupt, "wrong password", "Ctrl-C at ssh", "Ctrl-C while pairing"):
            with self.subTest(stopped=stopped), tempfile.TemporaryDirectory() as d, \
                    mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": d, "FRAME_CONTROL_DATA_DIR": d + "/data"}):
                on = {deck}

                def app():
                    fd.Registry().sync_from_config()

                def key_login(host, port, user, keys=()):
                    if host in on:  # as ssh saves it on first contact
                        with open(Path(d) / "known_hosts", "a", encoding="utf-8") as f:
                            f.write(f"{host} ssh-ed25519 {blobs[host]}\n")
                    return host == frame and host in on

                def pair(host, port, user, keys=()):
                    app()
                    if stopped == "Ctrl-C while pairing":
                        raise KeyboardInterrupt
                    return user, "declined"

                def answer(question=""):
                    app()
                    if "password" in question and isinstance(stopped, type):
                        raise stopped
                    return "y" if "password" in question and stopped else ""

                def login(args, **_):
                    app()
                    if stopped == "Ctrl-C at ssh":
                        raise KeyboardInterrupt
                    return mock.Mock(returncode=255)
                with mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key", make_key=mock.Mock(), say=mock.Mock(),
                                         key_login_works=key_login, pair_with_devkit=pair, resolved_ips=lambda h: [h] if h in blobs else [],
                                         port_open=lambda h, p=22, timeout=3: h in on, is_devkit=lambda h, *a, **k: h in on), \
                        mock.patch.object(discovery, "discover_devkit", side_effect=lambda: [{"host": None, "ips": [ip], "prefill": []} for ip in on]), \
                        mock.patch("builtins.input", side_effect=answer), \
                        mock.patch.object(frame_link, "matches_pinned_key", side_effect=lambda ip, p, keys: ip in on and ("ssh-ed25519", fd.fingerprint(blobs[ip])) in keys):
                    (Path(d) / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")
                    with mock.patch.object(fc.subprocess, "run", side_effect=login):
                        self.assertEqual(fc.main([]), 1)
                    app()
                    self.assertIsNone(fc.configured_host())
                    on = {frame}
                    self.assertEqual((fc.main([]), fc.configured_host()), (0, frame))

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
    def test_only_plain_lines_in_known_hosts_are_keys(self):
        key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fc, "SSH_DIR", Path(d)):
            for lines, expected in ((f"@cert-authority * {key}\n@revoked * {key}\n", []), (f"@revoked * {key}\nframe.local {key}\n", [tuple(key.split())])):
                (Path(d) / "known_hosts").write_text(lines, encoding="utf-8")
                self.assertEqual(fc.known_keys("frame.local"), expected)

    def test_what_helps_after_a_reset_depends_on_where_the_key_is(self):
        found = mock.Mock(stdout="# Host [192.168.1.50]:2222 found: line 4\n[192.168.1.50]:2222 ssh-ed25519 AAAA\n")
        with mock.patch.object(fc, "known_keys", return_value=["a key"]), mock.patch.object(fc, "say") as say, mock.patch.object(fc.frame_host, "run_ssh", return_value=found):
            fc.after_a_reset(("192.168.1.50", 2222), True)
            self.assertIn("use Check its key", say.call_args.args[0])
            fc.after_a_reset(("192.168.1.50", 2222), False)
            self.assertIn("known_hosts, delete line 4. Then", say.call_args.args[0])
        with mock.patch.object(fc, "known_keys", return_value=[]), mock.patch.object(fc, "say") as say:
            fc.after_a_reset(("192.168.1.50", 22), False)
            say.assert_not_called()

    def test_a_headset_the_app_knows_but_the_config_doesnt(self):
        """Its entry was removed from ~/.ssh/config, say. A login that fails there is an ordinary failure."""
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(
                fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key", say=mock.Mock(), make_key=mock.Mock(), saved_keys=mock.Mock(return_value=([("ssh-ed25519", "AAAA")], [], "app")),
                wont_start=mock.Mock(return_value=None), pick_host=mock.Mock(return_value=("192.168.1.60", 22)), key_login_works=mock.Mock(return_value=False),
                pair_with_devkit=mock.Mock(return_value=("steamos", "off")), send_password=mock.Mock(return_value=False)):
            self.assertEqual(fc.main([]), 1)
            self.assertIn("use Check its key", str(fc.say.call_args_list))
            # Known only by ssh, and found at a new address: the old key is saved for the address it had.
            fc.write_config("192.168.1.40")
            fc.say.reset_mock()
            fc.saved_keys.return_value = ([("ssh-ed25519", "AAAA")], [], "ssh")
            (Path(d) / "known_hosts").write_text("nas ssh-ed25519 AAAA\n192.168.1.40 ssh-ed25519 AAAA\n", encoding="utf-8")
            with mock.patch.object(fc, "known_keys", side_effect=lambda host, port: ["a key"] if host == "192.168.1.40" else []):
                self.assertEqual(fc.main([]), 1)
            self.assertNotIn("Check its key", str(fc.say.call_args_list))
            self.assertIn("known_hosts, delete line 2. Then", str(fc.say.call_args_list))

    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_the_port_the_alias_has(self):
        """A saved entry without a Port gets the one ssh takes for it. An address without a port gets the alias's, if it leads there,
        else the one ssh takes for that address."""
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", say=mock.Mock(), reachable=mock.Mock(return_value=True)):
            fc.write_config("192.168.1.50")
            ours = fc.CONFIG.read_text(encoding="utf-8")
            for block, port in ((ours, 22), (ours.replace("  Port 22\n", ""), 2222), (ours.replace("Port 22", "Port 2200"), 2200)):
                fc.CONFIG.write_text(f"{block}Host *\n  Port 2222\n", encoding="utf-8")
                self.assertEqual(fc.configured_host(), fc.join_port("192.168.1.50", port))
                for arg, expected in ((None, port), ("192.168.1.50", port), ("192.168.1.50:22", 22), ("192.168.1.60", 2222), ("192.168.1.60:22", 22)):
                    self.assertEqual(fc.pick_host(arg), ((arg or "192.168.1.50").split(":")[0], expected))
            fc.write_config("fd00::50", 2222)
            for arg, expected in (("fd00::50", 2222), ("[fd00::50]", 2222), ("[FD00::50]", 2222), ("[fd00::50]:22", 22), ("[fd00::60]:22", 22), ("[fd00::60]", 2222)):
                self.assertEqual(fc.pick_host(arg)[1], expected, arg)

    def test_an_ipv6_address_has_several_spellings(self):
        """The alias's port, its saved keys and what the app saved meanwhile go by the address, however it's written."""
        spellings = ("fd00::50", "fd00:0:0:0:0:0:0:50", "FD00:0000::0050")
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", say=mock.Mock(), reachable=mock.Mock(return_value=True)), \
                mock.patch.object(fc.frame_devices, "effective_port", return_value=22):
            for saved, typed in itertools.product(spellings, repeat=2):
                with self.subTest(saved=saved, typed=typed):
                    fc.write_config(saved, 2222)
                    self.assertEqual(fc.pick_host(typed), (typed, 2222))
                    self.assertTrue(fc.is_configured(typed, 2222, fc.configured_host()))
                    self.assertTrue(fc.write_config(typed, 2222, instead_of=[]))
                    self.assertEqual(fc.known_name(typed, 2222), "[fd00::50]:2222")
            self.assertEqual(fc.pick_host("fd00::51")[1], 22)
        self.assertEqual([fc.known_name(host) for host in ("Frame.Local", "192.168.1.50", "fe80::1%en0")], ["frame.local", "192.168.1.50", "fe80::1%en0"])

    def test_the_computers_own_ssh_config_counts(self):
        """/etc/ssh/ssh_config, which ssh leaves out with -F. So -F is only for a config that ssh wouldn't read by itself."""
        def ssh(args, **_):
            name, alone = args[-1], "-F" not in args
            return mock.Mock(returncode=0, stderr="", stdout=f"hostname {'192.168.1.50' if alone and name == 'frame' else name}\nport {2222 if alone and name in ('frame', '192.168.1.50') else 22}\n")
        with tempfile.TemporaryDirectory() as home, mock.patch.object(Path, "home", return_value=Path(home)), mock.patch.object(fc.frame_host, "run_ssh", side_effect=ssh), \
                mock.patch.multiple(fc, SSH_DIR=Path(home) / ".ssh", CONFIG=Path(home) / ".ssh" / "config", say=mock.Mock(), reachable=mock.Mock(return_value=True)), \
                mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_dir=home)) if os.name != "nt" else contextlib.nullcontext():
            for config in (None, "Host work\n  Port 2200\n"):
                if config:
                    fc.SSH_DIR.mkdir()
                    fc.CONFIG.write_text(config, encoding="utf-8")
                self.assertEqual((fc.pick_host("192.168.1.50"), fc.pick_host("192.168.1.60"), fc.pick_host(None)), (("192.168.1.50", 2222), ("192.168.1.60", 22), ("192.168.1.50", 2222)))
            # One that ssh refuses, say because others can write to it: what it says still counts.
            with mock.patch.object(fc.frame_host, "run_ssh", side_effect=lambda args, **_: mock.Mock(returncode=0, stdout="port 2222\n") if "-F" in args else mock.Mock(returncode=255, stdout="")):
                self.assertEqual(fc.frame_devices.effective_port("frame", fc.CONFIG), 2222)
            with mock.patch.object(fc, "CONFIG", Path(home) / "elsewhere"):
                self.assertEqual(fc.pick_host("192.168.1.50"), ("192.168.1.50", 22))

    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_every_login_goes_to_the_address_and_reads_the_saved_key(self):
        """What ssh makes of both logins, with a config that names other key files, hosts and ports."""
        rest = ("Host frame 192.168.1.60 fd00::60\n  HostName 10.0.0.9\n  UserKnownHostsFile /dev/null\n  StrictHostKeyChecking no\n"
                "Host *\n  UserKnownHostsFile ~/other_keys ~/.ssh/known_hosts2\n  GlobalKnownHostsFile /etc/other_keys\n")
        # The alias's block is still the old one while the logins are tried: none, or on either port.
        for (host, port), saved, old in itertools.product((("192.168.1.60", 22), ("fd00::60", 2222), ("fe80::1%en0", 22)), (True, False), (None, 22, 2222)):
            with self.subTest(host=host, port=port, saved=saved, old=old), tempfile.TemporaryDirectory(prefix="with space ") as d, \
                    mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key", make_key=mock.Mock(), say=mock.Mock(),
                                        pick_host=mock.Mock(return_value=(host, port)), saved_keys=mock.Mock(return_value=([("ssh-ed25519", "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh")] if saved else [], [], "ssh")), hand_written=mock.Mock(return_value=None),
                                        pair_with_devkit=mock.Mock(return_value=("deck", "off"))), mock.patch("builtins.input", return_value="y"):
                block = "\n".join(fc.config_block("10.0.0.5", old, "other")) + "\n" if old else ""
                fc.CONFIG.write_text(block + rest, encoding="utf-8")
                (Path(d) / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")
                logins, real = [], subprocess.run

                def run(args, logins=logins, real=real, **kwargs):
                    if args[0] != "ssh" or "-G" in args:  # a question about the config, or about ssh itself
                        return real(args, **kwargs)
                    logins.append(args)
                    return mock.Mock(returncode=255)
                with mock.patch.object(fc.subprocess, "run", side_effect=run):
                    self.assertEqual(fc.main([]), 1)
                self.assertEqual(len(logins), 2)
                for args in logins:
                    out = subprocess.run(["ssh", "-F", str(fc.CONFIG), "-G", *args[1:-1]], capture_output=True, text=True, check=True).stdout
                    said = dict(line.split(" ", 1) for line in out.splitlines() if " " in line)
                    self.assertEqual((said["hostname"], said["port"], said["user"]), (host, str(port), "deck" if "-p" in args else "other" if old else "steamos"))
                    self.assertIn(said["stricthostkeychecking"], ("true", "yes") if saved else ("accept-new",))
                    files = said["userknownhostsfile"]  # for a first connection, the user's own files still count
                    self.assertEqual("other_keys" not in files and files != "/dev/null", saved, files)
                    self.assertEqual(said["globalknownhostsfile"], "/dev/null" if saved else "/etc/other_keys")

    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_the_check_and_the_new_alias_agree(self):
        """Whatever block was there before, also one whose host can't be read, and whatever port follows further down."""
        old = {"none": "", "22 by default": fc.config_block("10.0.0.5"), "from before it had a Port": [line for line in fc.config_block("10.0.0.5") if "Port" not in line],
               "2222": fc.config_block("10.0.0.5", 2222), "a host with an underscore": fc.config_block("fe80::1%wl_0", 2222)}
        for (what, block), rest, port in itertools.product(old.items(), ("", "Host *\n  Port 2299\n", "Host frame\n  Port 2299\n"), (22, 2222)):
            with self.subTest(old=what, rest=rest, port=port), tempfile.TemporaryDirectory() as d, \
                    mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config"):
                fc.CONFIG.write_text("\n".join([*block, rest]), encoding="utf-8")

                def resolved(args):
                    out = subprocess.run(["ssh", "-F", str(fc.CONFIG), "-G", *args], capture_output=True, text=True, check=True).stdout
                    return {line for line in out.splitlines() if line.split()[0] in ("hostname", "port", "user")}
                with mock.patch.object(fc.frame_host, "run_ssh", return_value=mock.Mock(returncode=0)) as run, mock.patch.object(fc, "known_keys", return_value=[]):
                    self.assertTrue(fc.key_login_works("192.168.1.60", port, "deck"))
                check = resolved(run.call_args.args[0][1:-1])
                fc.write_config("192.168.1.60", port, "deck")
                self.assertEqual(check, resolved(["frame"]))

    def test_a_login_that_works_but_cannot_be_saved_says_so(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(
                fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", make_key=mock.Mock(), say=mock.Mock(), pick_host=mock.Mock(return_value=("192.168.1.60", 22)),
                saved_keys=mock.Mock(return_value=([], [], "ssh")), key_login_works=mock.Mock(return_value=True), write_config=mock.Mock(side_effect=PermissionError("read-only"))):
            self.assertEqual(fc.main([]), 1)
            self.assertIn("couldn't be saved", fc.say.call_args.args[0])

    def test_the_password_is_only_sent_after_a_yes_to_that_address(self):
        for host, port, shown in (("192.168.1.60", 22, "192.168.1.60"), ("fd00::60", 2222, "fd00::60 port 2222")):
            for answer in ("", "n", "no", "what", EOFError, KeyboardInterrupt, "y", " YES "):
                with self.subTest(host=host, answer=answer), tempfile.TemporaryDirectory() as d, \
                        mock.patch.object(fc, "SSH_DIR", Path(d)), mock.patch.object(fc, "CONFIG", Path(d) / "config"), \
                        mock.patch.object(fc, "KEY", Path(d) / "key"), mock.patch.object(fc, "make_key"), \
                        mock.patch.object(fc, "pick_host", return_value=(host, port)), \
                        mock.patch.object(fc, "saved_keys", return_value=([], [], "ssh")), \
                        mock.patch.object(fc, "key_login_works", return_value=False), \
                        mock.patch.object(fc, "pair_with_devkit", return_value=("deck", "off")), \
                        mock.patch.object(fc, "say"), \
                        mock.patch.object(fc.frame_host, "make_private", return_value=True), \
                        mock.patch("builtins.input", side_effect=[answer]) as asked, \
                        mock.patch.object(fc.subprocess, "run") as run:
                    (Path(d) / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")
                    run.return_value.returncode = 255
                    self.assertEqual(fc.main([]), 1)
                    self.assertEqual(asked.call_args.args[0], f"Send the Developer Mode password to deck at {shown}? "
                                     "Only if that's your Frame [y/N]: ")
                    self.assertEqual(run.called, answer in ("y", " YES "))
                    if run.called:
                        self.assertIn(f"deck@{host}", run.call_args.args[0])

    def test_a_paired_headset_is_only_accepted_with_its_key(self):
        args = dict(services=[FRAME], ssh=["192.168.1.50", "192.168.1.70"], keys=["pin"], configured="10.0.0.5")
        self.assertIsNone(self.find(**args))
        self.assertTrue(any("a different SSH key" in line for line in self.said), self.said)
        self.assertEqual(self.find(**args, key_at=["192.168.1.50"]), "192.168.1.50")
        self.assertEqual(self.find(**args, last_ips=["192.168.1.70"], key_at=["192.168.1.70"]), "192.168.1.70")

    def setup_paired(self, shown_key, argv=(), moved_by_app=False, damage=None, **patches):
        """main() for a headset paired at 10.0.0.5, when another address shows shown_key.
        moved_by_app: the app has since connected at that address, and moved the alias there.
        damage(home) then breaks something saved.
        -> (exit code, SSH config before, after, the ssh commands run)."""
        import frame_devices
        import frame_link
        saved = "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"
        self.said, logins = [], []

        def run(args, **kw):
            logins.append(args)
            return mock.Mock(returncode=255, stdout="", stderr="")
        shows = [("ssh-ed25519", frame_devices.fingerprint(shown_key or saved))]
        with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
            home = Path(d)
            (home / "known_hosts").write_text(f"10.0.0.5 ssh-ed25519 {saved}\n", encoding="utf-8")
            (home / "key.pub").write_text("ssh-ed25519 AAAA me", encoding="utf-8")
            replaced = {"SSH_DIR": home, "CONFIG": home / "config", "KEY": home / "key",
                        "make_key": mock.Mock(), "say": self.said.append,

                        "resolved_ips": lambda h: [] if h[0].isalpha() else [h],
                        "is_devkit": lambda h, *a, **k: h == "192.168.1.50",
                        "port_open": lambda h, *a, **k: h == "192.168.1.50",
                        "pair_with_devkit": mock.Mock(return_value=("steamos", "refused")), **patches}
            for name, value in replaced.items():
                stack.enter_context(mock.patch.object(fc, name, value))
            stack.enter_context(mock.patch.multiple(fc, hand_written=mock.Mock(return_value=None), wont_start=mock.Mock(return_value=None)))
            stack.enter_context(mock.patch.object(
                frame_link, "matches_pinned_key", side_effect=lambda ip, port, pins: any(k in shows for k in pins)))
            stack.enter_context(mock.patch("builtins.input", side_effect=lambda text: "y" if "password" in text else ""))
            stack.enter_context(mock.patch.object(discovery, "discover_devkit", return_value=[FRAME]))
            stack.enter_context(mock.patch.dict(
                os.environ, {"FRAME_CONTROL_SSH_DIR": d, "FRAME_CONTROL_DATA_DIR": str(home / "data")}))
            fc.write_config("10.0.0.5", 22, "steamos")
            if moved_by_app:
                registry = frame_devices.Registry()
                registry.sync_from_config()
                self.assertTrue(frame_devices.pinned(registry.by_alias(fc.FRAME_ALIAS)["id"]))
                # What frame_link does once a paired headset connects somewhere else.
                self.assertTrue(frame_devices.rewrite_block(fc.FRAME_ALIAS, hostname="192.168.1.50"))
                self.assertEqual(fc.known_keys("192.168.1.50"), [])
            if damage:
                damage(home)
            before = fc.CONFIG.read_text(encoding="utf-8")
            real = fc.frame_host.run_ssh
            stack.enter_context(mock.patch.object(
                fc.frame_host, "run_ssh", side_effect=lambda a, **k: (real if a[0] == "ssh-keygen" else run)(a, **k)))
            # main()'s password login is the only caller of subprocess.run left.
            real_run = fc.subprocess.run
            stack.enter_context(mock.patch.object(
                fc.subprocess, "run", side_effect=lambda a, **k: (run if a[0] == "ssh" else real_run)(a, **k)))
            try:
                code = fc.main(list(argv))
            except SystemExit as e:
                code = e.code
            (home / "known_hosts").chmod(0o600)
            self.known = (home / "known_hosts").read_text(encoding="utf-8")
            return code, before, fc.CONFIG.read_text(encoding="utf-8"), logins

    def test_setup_leaves_the_alias_alone_for_another_headsets_key(self):
        other = "AAAAC3NzaC1lZDI1NTE5AAAAIGJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJiYmJi"
        code, before, after, logins = self.setup_paired(other)
        self.assertEqual((code, after, logins), (1, before, []))
        self.assertTrue(any("a different SSH key" in line for line in self.said), self.said)
        # The same run with the saved key goes on to log in, and only to that key.
        _, _, after, logins = self.setup_paired(None)
        self.assertEqual(after, before)  # the password was wrong, so nothing is written
        self.assertEqual(len(logins), 2)
        for args in logins:
            self.assertIn("StrictHostKeyChecking=yes", args)

    def test_setup_holds_an_address_the_app_moved_to_to_the_paired_key(self):
        for argv in ([], ["192.168.1.50"]):
            with self.subTest(argv=argv):
                _, _, _, logins = self.setup_paired(None, argv, moved_by_app=True)
                self.assertEqual(len(logins), 2)  # the key check, then the password
                for args in logins:
                    self.assertIn("StrictHostKeyChecking=yes", args)
                self.assertNotIn("192.168.1.50", self.known)  # only once a login has worked

    def test_a_paired_headset_whose_key_is_lost_is_not_new(self):

        def pin(home):
            return next((home / "frame-control-hosts").iterdir())

        def devices(home):
            return home / "data" / "devices.json"

        def locked(path):
            path.chmod(0)
            if os.access(path, os.R_OK):
                self.skipTest("this user can read any file")
        cases = {"pin deleted": lambda home: pin(home).unlink(),
                 "pin damaged": lambda home: pin(home).write_bytes(b"\xff\xfe"),
                 "device list damaged": lambda home: devices(home).write_text("{"),
                 "device list null": lambda home: devices(home).write_text("null"),
                 "device list without a list": lambda home: devices(home).write_text('{"devices": {}}'),
                 "an entry that isn't understood": lambda home: devices(home).write_text(devices(home).read_text().replace('"alias"', '"aliaS"')),
                 "device list moved away": lambda home: devices(home).rename(home / "old.json")}
        if os.name != "nt":
            cases["device list a link to nowhere"] = lambda home: (devices(home).unlink(), devices(home).symlink_to(home / "not mounted"))
            cases["device list unreadable"] = lambda home: locked(devices(home))
            cases["pin unreadable"] = lambda home: locked(pin(home))
            cases["known_hosts unreadable"] = lambda home: (pin(home).unlink(), locked(home / "known_hosts"))
        for name, damage in cases.items():
            # Still answering where the app moved it, or found there with the alias elsewhere.
            for away in (False, True):
                def broken(home, damage=damage, away=away):
                    if away:
                        fc.write_config("10.0.0.9", 22, "steamos")
                    damage(home)
                with self.subTest(name, away=away):
                    code, before, after, logins = self.setup_paired(None, moved_by_app=True, damage=broken)
                    self.assertEqual((code, after, logins), (fc.KEY_PROBLEM, before, []))
                    self.assertTrue(any("SSH key saved for" in line for line in self.said), self.said)
                    self.assertEqual(any("Open Frame Control, or restart it" in line for line in self.said),
                                     any(word in name for word in ("list damaged", "null", "without", "understood", "away")), self.said)

    def test_a_lost_list_and_known_hosts(self):
        """The key that ssh has for the alias's address counts if it's one that the app had saved. Another computer may have had the address before."""
        import frame_devices as fd
        ours = "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"
        other = ours.replace("GFh", "GJi")
        for damage in ("null", None):
            for blob, stops in ((ours, False), (other, True)):
                with self.subTest(damage=damage, stops=stops), tempfile.TemporaryDirectory() as d, mock.patch.object(fc, "SSH_DIR", Path(d)), mock.patch.object(fc, "CONFIG", Path(d) / "config"), \
                        mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": d, "FRAME_CONTROL_DATA_DIR": d + "/data"}):
                    fc.write_config("192.168.1.60")
                    fd.Registry().sync_from_config()
                    fd.pin_key(fd.Registry().by_alias("frame")["id"], "ssh-ed25519", ours)
                    path = fd.Registry().path
                    path.write_text(damage) if damage else path.unlink()
                    (Path(d) / "known_hosts").write_text(f"192.168.1.60 ssh-ed25519 {blob}\n", encoding="utf-8")
                    if stops:
                        with self.assertRaisesRegex(ValueError, "damaged or missing"):
                            fc.paired_headset("192.168.1.60")
                    else:
                        self.assertEqual(fc.paired_headset("192.168.1.60"), ([("ssh-ed25519", ours)], [], "recorded"))
                    fd.Registry().sync_from_config()  # the app goes by the same
                    device = fd.Registry().by_alias("frame")
                    self.assertEqual((fd.pinned(device["id"]), fd.identity_established(device)), (not stops, True))
                    # The login is held to that key, whatever else known_hosts has for the address.
                    if not stops:
                        fd.forget_pin(device["id"])
                        with open(Path(d) / "known_hosts", "a", encoding="utf-8") as f:
                            f.write(f"192.168.1.60 ssh-ed25519 {other}\n")
                        with mock.patch.multiple(fc, say=mock.Mock(), make_key=mock.Mock(), wont_start=mock.Mock(return_value=None), pick_host=mock.Mock(return_value=("192.168.1.60", 22)),
                                                 key_login_works=mock.Mock(return_value=True)):
                            self.assertEqual(fc.main([]), 0)
                            self.assertEqual(fc.key_login_works.call_args.args[3], [("ssh-ed25519", ours)])
                    # Setup goes on doing so once the app lists it again, and if only the saved key is gone.
                    if stops:
                        with self.assertRaisesRegex(ValueError, "use Check its key"):
                            fc.paired_headset("192.168.1.60")
                    else:
                        fd.forget_pin(device["id"])
                        self.assertEqual(fc.paired_headset("192.168.1.60"), ([("ssh-ed25519", ours)], [], "recorded"))
                        (Path(d) / "known_hosts").write_text(f"192.168.1.60 ssh-ed25519 {other}\n", encoding="utf-8")
                        with self.assertRaisesRegex(ValueError, "use Check its key"):
                            fc.paired_headset("192.168.1.60")

    def test_a_removed_headset_comes_back_only_once_its_set_up(self):
        """Its old address may belong to another computer now."""
        import frame_devices as fd
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": d, "FRAME_CONTROL_DATA_DIR": d + "/data"}), \
                mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key", say=mock.Mock(), make_key=mock.Mock(),
                                    pick_host=mock.Mock(return_value=("192.168.1.61", 22)), key_login_works=mock.Mock(return_value=True)):
            fc.write_config("192.168.1.60")
            fd.Registry().sync_from_config()
            fd.Registry().remove_device(fd.Registry().by_alias("frame")["id"])
            for failure in (OSError("full"), SystemExit("locked")):
                with mock.patch.object(fc, "write_config", side_effect=failure), contextlib.suppress(SystemExit):
                    self.assertEqual(fc.main(["192.168.1.61"]), 1)
                fd.Registry().sync_from_config()
                self.assertIsNone(fd.Registry().by_alias("frame"))
            with mock.patch.object(fd.Registry, "undismiss", side_effect=fd.DeviceError("locked")):
                self.assertEqual(fc.main(["192.168.1.61"]), 0)
            self.assertIn("If Frame Control still needs something", fc.say.call_args.args[0])
            os.utime(fc.CONFIG, (1, 1))
            self.assertEqual(fc.main(["192.168.1.61"]), 0)
            self.assertIn("Frame Control can reach the Frame now", fc.say.call_args.args[0])
            self.assertGreater(fc.CONFIG.stat().st_mtime, 1)
            fd.Registry().sync_from_config()
            self.assertEqual(fd.Registry().by_alias("frame")["addresses"][0]["host"], "192.168.1.61")

    def test_done_says_if_frame_control_still_needs_something(self):
        """Only what setup knows is said: the login went by the app's own key, or the app hasn't had this headset."""
        import frame_devices as fd
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"FRAME_CONTROL_SSH_DIR": d, "FRAME_CONTROL_DATA_DIR": d + "/data"}), \
                mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key", say=mock.Mock(), make_key=mock.Mock(),
                                    pick_host=mock.Mock(return_value=("192.168.1.60", 22)), key_login_works=mock.Mock(return_value=True)):
            key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh"
            (Path(d) / "known_hosts").write_text(f"192.168.1.60 {key}\n", encoding="utf-8")
            fc.write_config("192.168.1.60")

            def app():
                fd.Registry().sync_from_config()
            app()
            now, perhaps = "\nDone. Frame Control can reach the Frame now. ", "\nDone. If Frame Control still needs something from you"
            for what, change, args, says in (
                    ("its own key", lambda: None, [], now), ("typed", lambda: None, ["192.168.1.60"], now), ("another address, maybe another key", lambda: None, ["192.168.1.61"], perhaps),
                    ("the list damaged", lambda: (Path(d) / "data" / "devices.json").write_text("null"), [], perhaps),
                    ("its key damaged", lambda: (app(), fd.known_hosts(fd.Registry().by_alias("frame")["id"]).write_bytes(b"\xff")), [], perhaps),
                    ("removed in Devices", lambda: ([fd.Registry().remove_device(device["id"]) for device in fd.Registry().devices()], shutil.rmtree(fd.pin_dir())), [], now),
                    ("everything of the app's deleted", lambda: (shutil.rmtree(Path(d) / "data"), shutil.rmtree(fd.pin_dir())), [], now)):
                with self.subTest(what):
                    change()
                    fc.write_config("192.168.1.60")
                    fc.pick_host.return_value = (args[0] if args else "192.168.1.60", 22)
                    self.assertEqual(fc.main(args), 0)
                    self.assertTrue(fc.say.call_args.args[0].startswith(says), fc.say.call_args_list)
                    if "removed" in what:
                        app()
                        self.assertTrue(fd.pinned(fd.Registry().by_alias("frame")["id"]))

    def test_setup_stops_when_the_saved_key_cannot_be_read(self):
        read = fc.known_keys
        failures = [fc.subprocess.TimeoutExpired("ssh-keygen", 5)]  # once: later reads work

        def known_keys(*args):
            if failures:
                raise failures.pop()
            return read(*args)
        code, before, after, logins = self.setup_paired(None, known_keys=known_keys)
        self.assertEqual((code, after, logins), (fc.KEY_PROBLEM, before, []))
        self.assertTrue(any("couldn't read the SSH key" in line for line in self.said), self.said)

    def test_a_first_setup_says_nothing_about_other_keys(self):
        """ssh has saved the key it met, which is the one it goes by."""
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(
                fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key", say=mock.Mock(), make_key=mock.Mock(), saved_keys=mock.Mock(return_value=([], [], "ssh")),
                pick_host=mock.Mock(return_value=("192.168.1.60", 22)), key_login_works=mock.Mock(return_value=True)):
            (Path(d) / "known_hosts").write_text("192.168.1.60 ssh-ed25519 AAAA\n", encoding="utf-8")
            self.assertEqual(fc.main([]), 0)
            self.assertNotIn("known_hosts", str(fc.say.call_args_list))
            self.assertIn("In a terminal: ssh frame", str(fc.say.call_args_list))

    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_only_the_saved_key_counts_for_a_paired_headset(self):
        """Read back from ssh with `ssh -G`."""
        config = ("Host frame *\n  HostKeyAlias other\n  UserKnownHostsFile /dev/null\n  StrictHostKeyChecking no\n  VerifyHostKeyDNS yes\n  UpdateHostKeys yes\n"
                  "  ControlPath /tmp/shared-%h\n  ControlMaster auto\n" + "  IgnoreUnknown KnownHostsCommand\n  KnownHostsCommand /bin/echo %H\n")
        keys = [("ssh-ed25519", "AAAAC3NzaC1lZDI1NTE5AAAAIGFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFh")]
        for port in (22, 2222):
            with self.subTest(port=port), tempfile.TemporaryDirectory(prefix="with space ") as d, mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config", KEY=Path(d) / "key"):
                fc.CONFIG.write_text(config, encoding="utf-8")
                with mock.patch.object(fc.frame_host, "run_ssh", return_value=mock.Mock(returncode=0)) as run:
                    fc.key_login_works("192.168.1.60", port, "steamos", keys)
                args = next(call.args[0] for call in run.call_args_list if "BatchMode=yes" in call.args[0])
                out = subprocess.run(["ssh", "-F", str(fc.CONFIG), "-G", *args[1:-1]], capture_output=True, text=True, check=True).stdout
                said = dict(line.split(" ", 1) for line in out.splitlines() if " " in line)
                file = Path(said["userknownhostsfile"])
                self.assertEqual(file.read_text(encoding="utf-8"), f"{said['hostkeyalias']} {' '.join(keys[0])}\n")
                self.assertIn(said["stricthostkeychecking"], ("true", "yes"))
                self.assertEqual((said["globalknownhostsfile"], said["verifyhostkeydns"], said.get("controlpath", "none"), said.get("knownhostscommand", "none")),
                                 ("/dev/null", "false", "none", "none"))

    @unittest.skipUnless(shutil.which("ssh"), "needs ssh")
    def test_an_entry_written_by_hand_counts_as_set_up(self):
        """However it's written. ssh -G answers "frame" for an entry without a HostName, and for no entry at all."""
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(fc, SSH_DIR=Path(d), CONFIG=Path(d) / "config"):
            self.assertIsNone(fc.address_before())
            more = Path(d) / "aliases"
            more.write_text("Host frame\n  User someone\n", encoding="utf-8")
            for config, expected in (("Host frame\n  User someone\n", "frame"), ("Host nas frame\n  User someone\n", "frame"), ('Host "frame"\n  User someone\n', "frame"),
                                     ("Host=frame\n  User=someone\n", "frame"), (f"Include {more.as_posix()}\n", "frame"), ("Host fr*\n  Port 2299\n", "frame:2299"),
                                     ("Host frame\n  HostName 192.168.1.50\n", "192.168.1.50"), ("Host frame\n  HostName fd00::50\n  Port 2222\n", "[fd00::50]:2222"),
                                     ("Match originalhost frame\n  HostName 192.168.1.50\n", "192.168.1.50"), ("Match originalhost frame\n  Port 2222\n", "frame:2222"), ("Host *\n  HostName 192.168.1.50\n", None),
                                     ("Host other\n  User me\n", None), ("# Host frame\nHost frame-2\n  User me\n", None), ("Host *\n  HostName %h.lan\n", None),
                                     (f"Host frame\n  User {getpass.getuser()}\n", "frame"), ("Host *\n  IdentityFile ~/.ssh/id_ed25519_frame\n  ControlPath ~/.ssh/%r@%C\n", None), ("Host *\n", None)):
                with self.subTest(config=config):
                    fc.CONFIG.write_text(config, encoding="utf-8")
                    if "Include" in config:  # Windows' ssh doesn't take every path there, and then it isn't an entry
                        says = subprocess.run(["ssh", "-F", str(fc.CONFIG), "-G", "frame"], capture_output=True, text=True).stdout
                        expected = expected if "user someone\n" in says else None
                        self.assertTrue(expected or os.name == "nt", says)
                    self.assertEqual(fc.address_before(), expected)
            fc.write_config("192.168.1.60")
            self.assertEqual(fc.address_before(), "192.168.1.60")


if __name__ == "__main__":
    unittest.main()
