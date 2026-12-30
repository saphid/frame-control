import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "ui"))
import frame_connect  # noqa: E402
import frame_devices  # noqa: E402
import frame_host  # noqa: E402


def inside(path, folder):
    path, folder = os.path.realpath(path), os.path.realpath(folder)
    return path == folder or path.startswith(folder + os.sep)


def snapshot(folder):
    """{relative path: (size, mtime)} for everything under FOLDER."""
    out = {}
    for base, dirs, files in os.walk(folder):
        for name in dirs + files:
            p = os.path.join(base, name)
            try:
                st = os.lstat(p)
            except OSError:
                continue
            out[os.path.relpath(p, folder)] = (st.st_size, st.st_mtime_ns)
    return out


class Sandbox(unittest.TestCase):
    """Tests once wrote a host-key pin into the real ~/.ssh/frame-control-hosts on every
    run (a server started without FRAME_CONTROL_SSH_DIR imported the real ~/.ssh/config)."""

    def test_home_and_ssh_dir_are_throwaway(self):
        tmp = tempfile.gettempdir()
        self.assertTrue(inside(Path.home(), tmp), Path.home())
        self.assertTrue(inside(os.path.expanduser("~"), tmp))
        for d in (frame_devices.ssh_dir(), frame_devices.pin_dir(), frame_connect.SSH_DIR,
                  os.environ["FRAME_CONTROL_SSH_DIR"], frame_host.cache_dir(), frame_host.data_dir()):
            self.assertTrue(inside(d, tmp), d)
            self.assertFalse(inside(d, sandbox.REAL_SSH_DIR), d)

    def test_cache_folders_on_every_platform_are_throwaway(self):
        """cache_dir() reads LOCALAPPDATA on Windows and XDG_CACHE_HOME on Linux, which a
        moved HOME alone doesn't cover: servers sweep staging folders there."""
        tmp = tempfile.gettempdir()
        for platform in ("MAC", "WINDOWS", None):
            with mock.patch.object(frame_host, "MAC", platform == "MAC"), \
                    mock.patch.object(frame_host, "WINDOWS", platform == "WINDOWS"):
                self.assertTrue(inside(frame_host.cache_dir("apk-sources"), tmp), platform)
        for name in ("LOCALAPPDATA", "APPDATA", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
            self.assertTrue(inside(os.environ[name], tmp), name)

    def run_it(self, command, cwd=None):
        done = subprocess.run(command, cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        return done.returncode, done.stdout + done.stderr

    @unittest.skipUnless(os.name == "posix" and shutil.which("ssh"), "needs OpenSSH, not on Windows")
    def test_ssh_goes_nowhere_but_here(self):
        """`ssh frame` finds this person's own Frame whatever $HOME says. ssh itself says where it would go."""
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder)
        (folder / "config").write_text("Host localhost\n HostName 10.0.0.7\n")
        (folder / "a.invalid").write_text("x")
        there = [["ssh", "10.0.0.7", "true"], ["ssh", "10.0.0.7", "id", "-G"], ["ssh", "-o", "HostName=10.0.0.7", "a.invalid"],
                 ["ssh", "-o", "HostName 10.0.0.7", "localhost", "true"], ["ssh", "localhost", "-o", "HostName=10.0.0.7", "true"],
                 ["ssh", "-F", "config", "localhost", "true"], ["ssh", "-J", "10.0.0.7", "localhost", "true"],
                 ["ssh", "-o", "ProxyCommand=nc 10.0.0.7 22", "localhost"], ["ssh", "--what"],
                 ["scp", "config", "10.0.0.7:x"], ["scp", "a.invalid", "10.0.0.7:x"], ["scp", "10.0.0.7:x", "."], ["sftp", "10.0.0.7"],
                 *(["ssh-keyscan", "-T", "1", *hosts] for hosts in (["10.0.0.7"], ["10.0.0.7", "127.0.0.1"], ["127.0.0.1,10.0.0.7"])),
                 ["ssh", "no-such-name-here", "true"], *([["rsync", "config", "10.0.0.7:x"]] if shutil.which("rsync") else [])]
        for command in there:
            code, _ = self.run_it(command, folder)
            calls = sandbox.headset_calls()
            self.assertNotEqual(code, 0, command)
            self.assertEqual(calls.count("\n"), 1, (command, calls))
        for command, says in ((["ssh", "-G", "frame"], "hostname frame\n"),  # not the address this person gave it
                              (["ssh", "-o", "BatchMode=yes", "nobody.invalid", "true"], "Could not resolve hostname")):
            self.assertIn(says, self.run_it(command, folder)[1])
        with socket.create_server(("127.0.0.1", 0)) as here:  # a server on this computer is reached, however it's named
            here.settimeout(20)
            port, options = str(here.getsockname()[1]), ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
            for command in (["ssh", *options, "-p", port, "localhost", "true"], ["scp", *options, "-P", port, "config", "127.0.0.1:x"],
                            ["scp", *options, "-P", port, "127.0.0.1:x", "."], ["ssh-keyscan", "-T", "2", "-p", port, "127.0.0.1"]):
                with subprocess.Popen(command, cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL) as started:
                    here.accept()[0].close()
                    started.kill()
        self.assertEqual(sandbox.headset_calls(), "")

    def test_configuration_queries_stop_at_the_destination_or_option_value(self):
        guard = sandbox.headset_guard
        options = ["-o", "BatchMode=yes", "-F", "two words/config", "-o", "ControlPath=none",
                   "-o", 'UserKnownHostsFile="two words/hosts"']
        for prefix in ([], ["-v"], ["-F", "two words/config", "-v"], options, ["-F", "none", *options]):
            with self.subTest(prefix=prefix):
                self.assertTrue(guard.prints_config([*prefix, "-G", "sample"]))
        for args in (["sample", "id", "-G"], [*options, "sample", "true", "-G"],
                     ["-F", "-G", "sample"], ["-o", "-G", "sample"], ["-i", "-G", "sample"],
                     ["--", "-G", "sample"], ["-xUnknown", "-G", "sample"]):
            with self.subTest(args=args):
                self.assertFalse(guard.prints_config(args))

    def test_only_configuration_queries_can_avoid_the_destination_check(self):
        guard = sandbox.headset_guard
        prefix = ["-o", "BatchMode=yes", "-F", "config file", "-v"]
        for args, output in (([*prefix, "-G", "sample"], ""),
                             ([*prefix, "sample", "id", "-G"], "hostname sample"),
                             (["-F", "-G", "sample"], "hostname sample"),
                             (["-o", "-G", "sample"], "hostname sample"),
                             (["--", "sample", "-G"], "hostname sample"),
                             (["sample"], "hostname localhost\nproxycommand example"),
                             (["sample"], "hostname localhost\nproxyjump example")):
            with self.subTest(args=args, output=output), mock.patch.object(guard, "refuse") as refused, \
                    mock.patch.object(guard, "elsewhere", side_effect=lambda h: h != "localhost"), \
                    mock.patch.object(os, "execv", side_effect=SystemExit(0)) as execute, \
                    mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)) as read:
                with self.assertRaises(SystemExit):
                    guard.main("/fixture/ssh", args)
                if output:
                    execute.assert_not_called()
                    refused.assert_called_once()
                    read.assert_called_once()
                else:
                    refused.assert_not_called()
                    read.assert_not_called()
                    execute.assert_called_once_with("/fixture/ssh", ["ssh", "-F", "/dev/null", *args])

    @unittest.skipUnless(os.name == "posix", "PATH wrappers are POSIX scripts")
    def test_nested_guards_keep_their_client_and_python_when_a_fixture_prepends_stubs(self):
        with tempfile.TemporaryDirectory(prefix="two words ") as tmp:
            root = Path(tmp)
            client, stubs = root / "client", root / "stubs"
            client.mkdir()
            stubs.mkdir()
            for path, script in ((client / "ssh", 'printf "%s\\n" "$@"'),
                                 (stubs / "python3", "exit 17"), (stubs / "ssh", "exit 19")):
                path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
                path.chmod(0o700)
            # Two fresh imports, as when a test starts another test process.
            child = """import os, shutil, subprocess, sys, sandbox
guard = shutil.which("ssh")
os.environ["PATH"] = os.pathsep.join([sys.argv[1], os.environ["PATH"]])
sys.exit(subprocess.call([guard, "-F", sys.argv[2], "-v", "-G", "sample"]))
"""
            parent = """import sandbox, subprocess, sys
sys.exit(subprocess.call([sys.executable, "-c", *sys.argv[1:]]))
"""
            config = str(root / "config file")
            env = {**os.environ, "TMPDIR": tmp, "PATH": os.pathsep.join([str(client), str(Path(sys.executable).parent)]),
                   "PYTHONPATH": str(ROOT / "tests")}
            done = subprocess.run([sys.executable, "-c", parent, child, str(stubs), config],
                                  env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stdout.splitlines()[-5:], ["-F", config, "-v", "-G", "sample"])
            self.assertIn("/dev/null", done.stdout.splitlines())

    def test_neither_does_python(self):
        """Pairing, and checking whether a headset answers, need no ssh, and its SSH port may be any."""
        for port in (22, 2222, frame_connect.DEVKIT_PORT, 443):
            self.assertFalse(frame_connect.port_open("10.0.0.7", port))
            self.assertEqual(sandbox.headset_calls(), f"a connection to 10.0.0.7 port {port}\n")
        for private in ("192.168.1.9", "100.64.0.9", "fe80::9"):  # home network, Tailscale, link-local
            self.assertFalse(frame_connect.port_open(private))
            self.assertIn(private, sandbox.headset_calls())
        self.assertFalse(frame_connect.port_open("1.1.1.1", 443))  # the internet: refused, but no headset is there
        self.assertEqual(sandbox.headset_calls(), "")
        code, _ = self.run_it([sys.executable, "-c", (
            "import sys; sys.path.insert(0, sys.argv[1]); import frame_connect; frame_connect.fetch_login('10.0.0.7')"), str(ROOT / "ui")])
        self.assertNotEqual(code, 0)
        self.assertEqual(sandbox.headset_calls(), "a connection to 10.0.0.7 port 32000\n")
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as one:  # looking for headsets with a datagram
            for address in ("10.0.0.7", "224.0.0.251"):  # the second is what every headset listens to
                with self.assertRaises(ConnectionRefusedError):
                    one.sendto(b"x", (address, 5353))
                self.assertEqual(sandbox.headset_calls(), f"a connection to {address} port 5353\n")
        with socket.create_server(("127.0.0.1", 0)) as here:
            for name in ("127.0.0.1", "localhost"):
                with socket.socket() as one:
                    one.connect((name, here.getsockname()[1]))
        self.assertEqual(sandbox.headset_calls(), "")

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("unshare") and shutil.which("ip") and
                         subprocess.run(["unshare", "--user", "--map-current-user", "--net", "true"], capture_output=True).returncode == 0,
                         "needs Linux that lets anyone make a network namespace, which Ubuntu doesn't by default")
    def test_the_offline_script_leaves_no_way_out(self):
        """Isolated Python doesn't load the guard, and neither does a full path."""
        code = ("import errno, socket\n"
                "here = socket.create_server(('127.0.0.1', 0)); socket.create_connection(here.getsockname(), 5)\n"
                "print(errno.errorcode[socket.socket().connect_ex(('10.0.0.7', 22))])")
        self.assertEqual(self.run_it([str(ROOT / "scripts/test-offline.sh"), sys.executable, "-I", "-c", code]), (0, "ENETUNREACH\n"))
        self.assertEqual(self.run_it([str(ROOT / "scripts/test-offline.sh"), "sh", "-c", "exit 3"])[0], 3)
        code = ("import os, subprocess, time\n"  # a program whose parent has gone is cleared away once it ends
                "pid = int(subprocess.check_output(['sh', '-c', 'sleep 0.1 >&2 & echo $!']))\n"
                "for _ in range(200):\n"
                "    time.sleep(0.05)\n"
                "    try: os.kill(pid, 0)\n"
                "    except ProcessLookupError: print('gone'); break")
        self.assertEqual(self.run_it([str(ROOT / "scripts/test-offline.sh"), sys.executable, "-c", code]), (0, "gone\n"))

    def test_a_test_that_tries_fails_by_name(self):
        code = ("import sandbox, unittest, frame_connect\n"
                "class T(unittest.TestCase):\n"
                "    def test_quiet(self): pass\n"
                "    def test_tries(self): frame_connect.port_open('10.0.0.7')\n"
                "    @classmethod\n"
                "    def tearDownClass(cls): LATE\n"
                "unittest.main()")
        for late, says in (("pass", ()), ("frame_connect.port_open('10.0.0.8')", ("After the last test", "10.0.0.8"))):
            for tests in (["T.test_quiet"], ["T"]):
                done = subprocess.run([sys.executable, "-c", code.replace("LATE", late), *tests], capture_output=True, text=True,
                                      env={**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "tests"), str(ROOT / "ui")])})
                expected = [*says, *(["While __main__.T.test_tries ran", "10.0.0.7 port 22"] if tests == ["T"] else [])]
                self.assertEqual(done.returncode, 1 if expected else 0, done.stderr)
                for text in expected:
                    self.assertIn(text, done.stderr)
                self.assertNotIn("test_quiet ran", done.stderr)

    def test_everything_here_that_starts_the_server_is_in_it(self):
        starts = re.compile(r"^\s*(import|from) server\b|LoopbackServer|[\"']server\.py[\"']", re.M)
        covered = re.compile(r"^\s*(import sandbox|from sandbox |import test_|from test_)", re.M)
        found = [f.name for f in sorted(Path(__file__).resolve().parent.glob("*.py"))
                 if starts.search(f.read_text(encoding="utf-8")) and not covered.search(f.read_text(encoding="utf-8"))]
        self.assertEqual(found, ["phone_hfp_sim.py"])  # refuses to run outside its own container

    def test_end_to_end_tests_stay_out_of_it(self):
        """tests/e2e keeps the container's real home (OpenSSH reads ~/.ssh from the password
        database, not $HOME), so nothing there may import sandbox, even through a test_* module."""
        here = Path(__file__).resolve().parent
        pattern = re.compile(r"^\s*(import sandbox|from sandbox |import test_|from test_)", re.M)
        for f in [*(here / "e2e").glob("*.py"), *(here / "smoke").glob("*.py"), here / "apk_fixtures.py"]:
            self.assertIsNone(pattern.search(f.read_text(encoding="utf-8")), f)

    def test_end_to_end_tests_start_no_server_outside_their_container(self):
        """Plain discovery over tests/e2e, with or without FRAME_E2E=1, must skip everything
        and never start ui/server.py: outside scripts/e2e.sh's container it would run on
        this computer's real app data, ~/.ssh and cache."""
        e2e = str(Path(__file__).resolve().parent / "e2e")
        code = ("import io, sys, unittest; sys.path.insert(0, sys.argv[1]); import harness; calls = []\n"
                "harness.Server.start = classmethod(lambda cls: calls.append(cls))\n"
                "suite = unittest.defaultTestLoader.discover(sys.argv[1], top_level_dir=sys.argv[1])\n"
                "r = unittest.TextTestRunner(stream=io.StringIO()).run(suite)\n"
                "print(len(calls), r.testsRun, len(r.skipped), len(r.errors) + len(r.failures))")
        for extra in ({}, {"FRAME_E2E": "1"}):
            env = {k: v for k, v in os.environ.items() if not k.startswith("FRAME_E2E")}
            env.update(extra, PYTHONDONTWRITEBYTECODE="1")
            out = subprocess.run([sys.executable, "-c", code, e2e], env=env, capture_output=True, text=True,
                                 timeout=120)
            self.assertEqual(out.returncode, 0, out.stderr[-2000:])
            started, ran, skipped, broken = map(int, out.stdout.split())
            self.assertEqual((started, broken), (0, 0), (extra, out.stdout))
            self.assertEqual(ran, skipped, (extra, out.stdout))
            self.assertGreater(skipped, 0, extra)

    def test_child_processes_inherit_it(self):
        out = subprocess.run(
            [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import frame_devices, frame_connect;"
             " from pathlib import Path; print(Path.home()); print(frame_devices.ssh_dir()); print(frame_connect.SSH_DIR)",
             str(ROOT / "ui")], env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True, text=True, check=True).stdout.split("\n")
        for d in filter(None, out):
            self.assertFalse(inside(d, sandbox.REAL_SSH_DIR), d)
            self.assertTrue(inside(d, tempfile.gettempdir()), d)

    def test_real_ssh_folder_untouched_by_tests_that_start_servers(self):
        """Reruns, from the environment the suite was started in, the tests that used to
        leak (servers started without FRAME_CONTROL_SSH_DIR) plus the device and connect
        tests, and checks nothing under the real ~/.ssh changed."""
        real = sandbox.REAL_SSH_DIR
        if inside(real, tempfile.gettempdir()):
            self.skipTest("this run's HOME is already a temporary folder")
        before = snapshot(real)
        env = {k: v for k, v in sandbox.ORIGINAL_ENV.items() if k != "FRAME_CONTROL_SSH_DIR"}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        r = subprocess.run([sys.executable, "-m", "unittest", "-q", "test_server.OneServer", "test_server.LocalMode",
                            "test_devices", "test_connect"],
                           cwd=str(Path(__file__).resolve().parent), env=env, capture_output=True, text=True,
                           timeout=300)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        after = snapshot(real)
        changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k)
                         and not k.startswith("agent"))  # ssh-agent sockets come and go on their own
        self.assertEqual(changed, [], f"tests changed the real {real}")


if __name__ == "__main__":
    unittest.main()
