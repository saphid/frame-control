"""Whom setup in a terminal logs in to, with real SSH servers on this computer and whatever ~/.ssh/config says.

Run: python3 -m unittest discover -s tests -p "test_real_ssh.py"
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import getpass
import io
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))

import frame_connect as fc  # noqa: E402

SSHD = next((path for path in (shutil.which("sshd"), "/usr/sbin/sshd") if path and os.access(path, os.X_OK)), None)
ME = getpass.getuser()


@unittest.skipUnless(SSHD and shutil.which("ssh") and os.name != "nt", "needs sshd")
class RealServers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory(prefix="ssh-")
        cls.addClassCleanup(folder.cleanup)
        cls.dir = Path(folder.name)
        cls.key("me")
        shutil.copy(cls.dir / "me.pub", cls.dir / "authorized")
        cls.frame, cls.other = cls.serve("frame"), cls.serve("other")  # (port, (key type, key))
        if cls.ssh("-o", "StrictHostKeyChecking=no", "-p", str(cls.frame[0]), "127.0.0.1", "true").returncode:
            raise unittest.SkipTest("this computer's sshd doesn't run for a normal user")

    @classmethod
    def key(cls, name):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(cls.dir / name)], check=True, stdin=subprocess.DEVNULL)

    @classmethod
    def ssh(cls, *args):
        return subprocess.run(["ssh", "-F", "none", "-o", "BatchMode=yes", "-o", "UserKnownHostsFile=/dev/null", "-o", "IdentitiesOnly=yes", "-i", str(cls.dir / "me"), *args],
                              capture_output=True, stdin=subprocess.DEVNULL, timeout=20)

    @classmethod
    def serve(cls, name):
        cls.key(name)
        subprocess.run(["ssh-keygen", "-q", "-t", "ecdsa", "-N", "", "-f", str(cls.dir / f"{name}-ecdsa")], check=True, stdin=subprocess.DEVNULL)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        conf = cls.dir / f"{name}.conf"
        conf.write_text(f"Port {port}\nListenAddress 127.0.0.1\nHostKey {cls.dir / name}\nHostKey {cls.dir / name}-ecdsa\nPidFile none\nAuthorizedKeysFile {cls.dir}/authorized\nStrictModes no\n"
                        "PasswordAuthentication no\nKbdInteractiveAuthentication no\n", encoding="utf-8")
        # Newer servers stop answering an address after a few refused connections, which is what these tests make.
        plain = conf.read_text(encoding="utf-8")
        conf.write_text(plain + "PerSourcePenalties no\nMaxStartups 100\n", encoding="utf-8")
        if subprocess.run([SSHD, "-t", "-f", str(conf)], capture_output=True).returncode:
            conf.write_text(plain, encoding="utf-8")
        server = subprocess.Popen([SSHD, "-D", "-f", str(conf), "-E", str(cls.dir / f"{name}.log")], stdin=subprocess.DEVNULL)
        cls.addClassCleanup(server.wait)
        cls.addClassCleanup(server.kill)
        for _ in range(100):
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 1):
                break
            time.sleep(0.05)
        return port, tuple((cls.dir / f"{name}.pub").read_text(encoding="utf-8").split()[:2])

    def logged_in(self, server):
        return (self.dir / f"{server}.log").read_text(encoding="utf-8").count("Accepted publickey")

    proxy_setting = None

    def fixture_route(self, args, run):
        """Read the client's chosen proxy, but model its destination with our two loopback listeners.
        Never ask the test guard to execute a proxy or an arbitrary command from a config file.
        """
        result = run(["ssh", "-G", *args[1:]], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                     check=True, timeout=10)
        options = dict(line.split(" ", 1) for line in result.stdout.splitlines() if " " in line)
        self.assertEqual(options["hostname"], "127.0.0.1")
        port = int(options["port"])
        self.assertIn(port, (self.frame[0], self.other[0]))
        if self.proxy_setting == "ProxyJump":
            # The jump relays to the requested port.
            self.assertEqual(options["proxyjump"], f"{ME}@localhost:{self.frame[0]}")
        else:
            # The command always redirects to the wrong server. Check the client's
            # authentication policy too, since the test does not start that command.
            self.assertIn(f"-W 127.0.0.1:{self.other[0]} ", options["proxycommand"])
            self.assertIn("NoHostAuthenticationForProxyCommand=no", args)
            self.assertIn(options.get("nohostauthenticationforproxycommand", "no"), ("no", "false"))
            port = self.other[0]
        return ["ssh", "-o", "ProxyCommand=none", "-o", f"Port={port}", *args[1:]]

    def setup_python(self, home, port, keys=None, in_the_app=True):
        """frame_connect.main() for an address on this computer. keys: the paired headset's, else what's saved in home.
        -> (exit code, what it said)"""
        real, run = fc.frame_host.run_ssh, subprocess.run

        def own(args, run=real, **kwargs):  # ssh finds ~/.ssh through the user's account, so name the config
            if args[0] == "ssh":
                args = [f"Port={port}" if a == "Port=22" else str(port) if args[i - 1] == "-p" else a for i, a in enumerate(args)]
                if "-F" not in args:
                    args = ["ssh", "-F", str(home / "config"), *args[1:]]
                # run_ssh itself calls the patched subprocess.run. Model the route
                # just once, on the final call with all login options in place.
                if self.proxy_setting and run is not real and not sandbox.headset_guard.prints_config(args[1:]):
                    args = self.fixture_route(args, run)
            return run(args, **kwargs)

        def password(args, **kwargs):
            return own([args[0], "-o", "BatchMode=yes", *args[1:]] if args[0] == "ssh" else args, run, **{"capture_output": True, **kwargs})
        out = io.StringIO()
        with mock.patch.multiple(fc, SSH_DIR=home, CONFIG=home / "config", KEY=self.dir / "me", DEVKIT_KEY=self.dir / "me", make_key=mock.Mock(), USER_FROM_ENV=True,
                                 FRAME_USER=ME,
                                 **({} if keys is None else {"saved_keys": mock.Mock(return_value=(keys, [], "app" if in_the_app else "ssh"))}),
                                 pick_host=mock.Mock(return_value=("127.0.0.1", 22)), pair_with_devkit=lambda h, p, u, *_: (u, "no pairing here")), \
                mock.patch.object(fc.frame_host, "run_ssh", side_effect=own), mock.patch.object(fc.subprocess, "run", side_effect=password), \
                mock.patch("builtins.input", return_value="y"), contextlib.redirect_stdout(out):
            return fc.main([]), out.getvalue()

    def setup_shell(self, home, port):
        """scripts/connect.sh without Python, for the same."""
        tools = home / "bin"
        tools.mkdir()
        for tool, body in {"ssh": f'for a; do shift; [ "$a" != Port=22 ] || a=Port={port}; set -- "$@" "$a"; done; exec {shlex.quote(shutil.which("ssh"))} -F "$HOME/.ssh/config" "$@"', "curl": "exit 1", "python3": "exit 1", "nc": "exit 0",
                           "ssh-keygen": f'[ "$1" != -F ] || set -- "$@" -f "$HOME/.ssh/known_hosts"; exec {shutil.which("ssh-keygen")} "$@"',
                           "ssh-copy-id": "exit 1"}.items():
            (tools / tool).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
            (tools / tool).chmod(0o755)
        for name in ("id_ed25519_frame", "id_rsa_frame_devkit"):
            for end in ("", ".pub"):
                shutil.copy(self.dir / f"me{end}", home / ".ssh" / (name + end))
        r = subprocess.run([shutil.which("zsh"), str(ROOT / "scripts" / "connect.sh"), "127.0.0.1"], input="y\n", capture_output=True, text=True, timeout=60,
                           env={**os.environ, "HOME": str(home), "FRAME_USER": ME, "FRAME_ALIAS": "frame", "PATH": f"{tools}:{os.environ['PATH']}"})
        return r.returncode, r.stdout + r.stderr

    def settings(self):
        """name: (lines, whether they stop the login; None: a jump host)."""
        port, key = self.other
        shared = self.dir / "shared"
        proxy = f"{shutil.which('ssh')} -F none -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -i {self.dir}/me -W 127.0.0.1:%d -p {self.frame[0]} {ME}@127.0.0.1"
        out = {
            "nothing": ("  Compression no", False),
            "User": ("  User nobody", False),
            "HostName": ("  HostName 192.0.2.1", False),
            "Port": (f"  Port {port}", False),
            "StrictHostKeyChecking": ("  StrictHostKeyChecking no", False),
            "UserKnownHostsFile": ("  UserKnownHostsFile /dev/null", False),
            "UserKnownHostsFile and GlobalKnownHostsFile": (f"  UserKnownHostsFile {self.dir}/others\n  GlobalKnownHostsFile {self.dir}/others", False),
            "HostKeyAlias": (f"  HostKeyAlias other\n  UserKnownHostsFile {self.dir}/others", False),
            "VerifyHostKeyDNS": ("  VerifyHostKeyDNS yes", False),
            "NoHostAuthenticationForLocalhost": ("  NoHostAuthenticationForLocalhost yes", False),
            "UpdateHostKeys": ("  UpdateHostKeys yes", False),
            "ControlPath": (f"  ControlMaster no\n  ControlPath {shared}", False),
            "ProxyCommand": (f"  ProxyCommand {proxy % port}", True),
            "ProxyJump": (f"  ProxyJump {ME}@localhost:{self.frame[0]}", None),
        }
        if not subprocess.run(["ssh", "-F", "none", "-o", "KnownHostsCommand=none", "-G", "localhost"], capture_output=True).returncode:
            out["KnownHostsCommand"] = (f"  KnownHostsCommand /bin/echo %H {' '.join(key)}", False)
        if not subprocess.run(["ssh", "-F", "none", "-o", "NoHostAuthenticationForProxyCommand=no", "-G", "localhost"], capture_output=True).returncode:
            out["NoHostAuthenticationForProxyCommand with a ProxyCommand"] = (f"  NoHostAuthenticationForProxyCommand yes\n  ProxyCommand {proxy % port}", True)
        return out

    def each_config(self):
        """Every setting, for the alias and for the address, in a Host entry, a Match block and an included file."""
        (self.dir / "others").write_text("".join(f"{name} {' '.join(self.other[1])}\n" for name in ("other", "127.0.0.1", "frame")), encoding="utf-8")
        for name, (lines, blocks) in self.settings().items():
            for how, config in (("Host", f"Host frame 127.0.0.1\n{lines}\n"), ("Match", f"Match originalhost frame,127.0.0.1\n{lines}\n"), ("Include", f"Include {self.dir}/included\n")):
                everyone = "Host * !localhost" if blocks is None else "Host *"  # the jump host isn't reached through itself
                (self.dir / "included").write_text(f"{everyone}\n{lines}\n", encoding="utf-8")
                yield name, how, config, blocks

    @contextlib.contextmanager
    def shared_connection(self):
        """One to the other computer that's open all the time, as `ControlMaster auto` leaves it."""
        master = subprocess.Popen(["ssh", "-F", "none", "-M", "-S", str(self.dir / "shared"), "-N", "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                                   "-o", "IdentitiesOnly=yes", "-i", str(self.dir / "me"), "-p", str(self.other[0]), f"{ME}@127.0.0.1"], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            for _ in range(100):
                if (self.dir / "shared").exists():
                    break
                time.sleep(0.05)
            yield
        finally:
            master.terminate()
            master.wait()

    def check(self, setup, known, ways=("Host",), block="", only=None, everyone="  Port 9\n"):
        """The Frame's address: it logs in there. The other computer's: it never does, and saves nothing."""
        with self.shared_connection():
            for name, how, config, blocks in self.each_config():
                if how not in ways or only and name not in only:
                    continue
                for server, (port, _) in (("frame", self.frame), ("other", self.other)):
                    with self.subTest(setting=name, how=how, server=server), tempfile.TemporaryDirectory(prefix="home-") as d:
                        home = Path(d)
                        (home / ".ssh").mkdir()
                        known_hosts = home / ".ssh" / "known_hosts"
                        known_hosts.write_text(known(port), encoding="utf-8")
                        jump = f"Host localhost\n  StrictHostKeyChecking no\n  UserKnownHostsFile /dev/null\n  IdentityFile {self.dir}/me\n" if blocks is None else ""
                        (home / ".ssh" / "config").write_text(f"{block}{config}{jump}Host *\n{everyone}  UserKnownHostsFile {known_hosts}\n", encoding="utf-8")
                        before, logins = (home / ".ssh" / "config").read_text(encoding="utf-8"), self.logged_in("other")
                        with mock.patch.object(self, "proxy_setting", name if "Proxy" in name else None):
                            code, said = setup(home, port)
                        after = (home / ".ssh" / "config").read_text(encoding="utf-8")
                        if server == "frame" and not blocks:
                            self.assertEqual(code, 0, said)
                            self.assertIn("  HostName 127.0.0.1\n", after)
                            says = subprocess.run(["ssh", "-F", str(home / ".ssh" / "config"), "-G", "frame"], capture_output=True, text=True, check=True).stdout
                            self.assertIn("\nport 22\n", says)  # so does the alias from now on
                        if server == "other" or blocks:
                            self.assertNotEqual(code, 0, said)
                            self.assertEqual(after, before)
                            if "ProxyCommand" not in name:
                                self.assertEqual(self.logged_in("other"), logins, said)
                        self.assertNotIn(self.other[1][1], known_hosts.read_text(encoding="utf-8"))

    def paired(self, *ways):
        self.check(lambda home, port: self.setup_python(home / ".ssh", port, [self.frame[1]]), known=lambda port: "", ways=ways)

    def test_a_paired_headset_has_to_prove_its_key(self):
        self.paired("Host")

    def test_also_with_a_match_block(self):
        self.paired("Match")

    def test_also_with_an_included_file(self):
        self.paired("Include")

    @staticmethod
    def block(host, port=22):
        """What setup saved before."""
        return "\n".join(fc.config_block(host, port, ME)) + "\n"

    def line(self, port, key):
        """In known_hosts, for a server on this port, and for port 22 as setup sees it."""
        return f"127.0.0.1,[127.0.0.1]:{port} {key if isinstance(key, str) else ' '.join(key)}\n"

    def frames_key(self, port):
        return self.line(port, self.frame[1])

    def test_so_does_one_that_only_known_hosts_knows_if_it_was_found_elsewhere(self):
        self.check(lambda home, port: self.setup_python(home / ".ssh", port, in_the_app=False), known=lambda port: f"192.0.2.40 {' '.join(self.frame[1])}\n",
                   block=self.block("192.0.2.40"))

    @unittest.skipUnless(shutil.which("zsh"), "needs zsh")
    def test_connect_sh_without_python_goes_to_the_address_it_shows(self):
        """For everything else, ssh's own rules apply, the port in the user's own config too."""
        self.check(self.setup_shell, known=self.frames_key, only=("nothing", "User", "HostName", "ControlPath"), everyone="")

    def each_setup(self, port, known, config="", keys=None, in_the_app=True, only=None):
        """Both, in a new home. -> (which, exit code, what it said, known_hosts afterwards)"""
        for which in ("python", "connect.sh") if shutil.which("zsh") and not keys else ("python",):
            if only and which != only:
                continue
            with self.subTest(which=which), tempfile.TemporaryDirectory(prefix="home-") as d:
                ssh = Path(d) / ".ssh"
                ssh.mkdir()
                (ssh / "known_hosts").write_text(known, encoding="utf-8")
                (ssh / "config").write_text(f"{config.replace('@HOME@', d)}Host *\n  UserKnownHostsFile {ssh}/known_hosts\n", encoding="utf-8")
                code, said = self.setup_shell(Path(d), port) if which == "connect.sh" else self.setup_python(ssh, port, keys, in_the_app)
                self.config = (ssh / "config").read_text(encoding="utf-8")
                yield which, code, said, (ssh / "known_hosts").read_text(encoding="utf-8")

    def test_a_first_connection_goes_by_sshs_own_rules(self):
        """known_hosts has a key for the address already."""
        for port, works in ((self.frame[0], True), (self.other[0], False)):
            for _, code, said, after in self.each_setup(port, self.frames_key(port)):
                self.assertEqual((code == 0, after), (works, self.frames_key(port)), said)
                self.assertEqual("take '127.0.0.1' out of line 1" in said, not works, said)

    def test_old_keys_stay_in_known_hosts(self):
        """ssh itself would take out one that the server doesn't have any more, and add its other ones."""
        port, old = self.frame[0], self.dir / "old"
        if not old.exists():
            subprocess.run(["ssh-keygen", "-q", "-t", "rsa", "-b", "2048", "-N", "", "-f", str(old)], check=True)
        frame, rsa = " ".join(self.frame[1]), " ".join((self.dir / "old.pub").read_text(encoding="utf-8").split()[:2])
        known = f"[127.0.0.1]:{port} {frame}\n[127.0.0.1]:{port} {rsa}\n"
        for _, code, said, after in self.each_setup(port, known, "Host *\n  UpdateHostKeys yes\n", in_the_app=False):
            self.assertEqual((code, after), (0, known), said)

    def test_an_entry_by_hand_may_keep_the_key_elsewhere(self):
        """known_hosts still has another computer's key for the address. The entry knows better, by a name or a file of its own."""
        stale, key = self.line(self.frame[0], self.other[1]), " ".join(self.frame[1])
        (self.dir / "mine").write_text(self.frames_key(self.frame[0]), encoding="utf-8")
        for lines, known in (("  HostKeyAlias mine\n", f"{stale}mine {key}\n"), (f"  UserKnownHostsFile {self.dir}/mine\n", stale)):
            for before in ("", self.block("127.0.0.1")):  # the first time, and once setup has saved its own entry too
                for _, code, said, after in self.each_setup(self.frame[0], known, f"{before}Host frame\n  HostName 127.0.0.1\n{lines}", in_the_app=False):
                    self.assertEqual((code, after), (0, known), said)

    @unittest.skipUnless(shutil.which("zsh"), "needs zsh")
    def test_connect_sh_without_python_keeps_the_port_the_alias_has(self):
        """Another computer answers on 22 there."""
        port = self.frame[0]
        no_port = self.block("127.0.0.1").replace("  Port 22\n", "")
        for config in (f"Host frame\n  HostName 127.0.0.1\n  Port {port}\n", f"{no_port}Host *\n  Port {port}\n", self.block("127.0.0.1", port)):
            logins = self.logged_in("other")
            for which, code, said, _ in self.each_setup(self.other[0], "", config, only="connect.sh"):
                self.assertEqual((code, self.logged_in("other")), (0, logins), said)
                self.assertIn(f"found: 127.0.0.1 port {port}\n", said)
                self.assertIn(f"  HostName 127.0.0.1\n  Port {port}\n", self.config)
        # An address that the alias doesn't lead to gets the port that ssh takes for it, and shows it.
        for config, shown, expected in ((f"Host frame\n  HostName 192.0.2.40\n  Port {self.other[0]}\n", "127.0.0.1", 22), (f"Host 127.0.0.1\n  Port {port}\n", f"127.0.0.1 port {port}", port)):
            for which, code, said, _ in self.each_setup(port if expected == 22 else self.other[0], "", config, only="connect.sh"):
                self.assertEqual(code, 0, said)
                self.assertIn(f"found: {shown}\n", said)
                self.assertIn(f"  HostName 127.0.0.1\n  Port {expected}\n", self.config)

    def test_a_config_that_ssh_refuses_is_mentioned(self):
        for _, code, said, _ in self.each_setup(self.frame[0], "", "Host *\n  NoSuchOption yes\n", keys=[self.frame[1]]):
            self.assertEqual(code, 0, said)
            self.assertIn("in a terminal won't start: ", said)
            self.assertIn("nosuchoption", said.lower())

    def test_a_revoked_key_stays_revoked(self):
        for code, said, after in ((c, s, a) for _, c, s, a in self.each_setup(self.frame[0], f" @revoked * {' '.join(self.frame[1])}\n", keys=[self.frame[1]])):
            self.assertNotEqual(code, 0, said)
            self.assertNotIn("Done", said)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fc, "SSH_DIR", Path(d)):
            (Path(d) / "known_hosts2").write_text("@revoked * ssh-ed25519 AAAA\n", encoding="utf-8")
            options = fc.login_options("127.0.0.1", 22, [self.frame[1]])
            file = next(option for option in options if option.startswith("UserKnownHostsFile="))
            self.assertIn("@revoked * ssh-ed25519 AAAA\n", Path(file.split("=", 1)[1].strip('"')).read_text(encoding="utf-8"))

    def test_what_known_hosts_has_for_the_new_address(self):
        """It's said only if `ssh frame` really won't connect: another type of the Frame's own key is fine."""
        ecdsa = " ".join((self.dir / "frame-ecdsa.pub").read_text(encoding="utf-8").split()[:2])
        for known, in_the_app, expected in ((self.line(self.frame[0], ecdsa), False, (0, False)), (self.line(self.frame[0], self.other[1]), True, (0, True)),
                                            (self.line(self.frame[0], self.other[1]), False, (1, True))):
            for _, code, said, after in self.each_setup(self.frame[0], known, keys=[self.frame[1]], in_the_app=in_the_app):
                self.assertEqual((code, "take '127.0.0.1' out of line 1" in said), expected, said)
                self.assertEqual(after, known)


if __name__ == "__main__":
    unittest.main()
