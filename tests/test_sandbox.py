import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import os
import re
import shutil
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

    def refused(self, said, *commands):
        for command in commands:
            done = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
            self.assertNotEqual(done.returncode, 0, command)
            self.assertIn(said, sandbox.headset_calls(), command)

    @unittest.skipUnless(os.name == "posix" and shutil.which("ssh"), "needs OpenSSH, not on Windows")
    def test_no_test_reaches_a_headset_over_ssh(self):
        """`ssh frame` finds this person's own Frame whatever $HOME says."""
        self.refused("ssh frame true", ["ssh", "frame", "true"])
        self.refused("ssh -o BatchMode=yes -o HostName=10.0.0.7 x.invalid id -G",
                     ["ssh", "-o", "BatchMode=yes", "-o", "HostName=10.0.0.7", "x.invalid", "id -G"])
        self.refused("frame", ["scp", "a", "frame:b"], ["sftp", "frame"], ["ssh-keyscan", "-T", "1", "frame"])
        if shutil.which("rsync"):
            self.refused("frame rsync --server", ["rsync", __file__, "frame:b"])
        for command, says in ((["ssh", "-G", "frame"], "hostname frame\n"),  # not the address this person gave it
                              (["ssh", "-o", "BatchMode=yes", "nobody.invalid", "true"], "Could not resolve hostname")):
            done = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL)
            self.assertIn(says, done.stdout + done.stderr)
        self.assertEqual(sandbox.headset_calls(), "")

    def test_no_test_reaches_a_headset_from_python(self):
        """Pairing, and checking whether a headset answers, need no ssh."""
        for port in (22, frame_connect.DEVKIT_PORT):
            self.assertFalse(frame_connect.port_open("10.0.0.7", port))
            self.assertEqual(sandbox.headset_calls(), f"a connection to 10.0.0.7 port {port}\n")
        self.refused("a connection to 10.0.0.7 port 32000", [sys.executable, "-c", (
            "import sys; sys.path.insert(0, sys.argv[1]); import frame_connect; frame_connect.fetch_login('10.0.0.7')"), str(ROOT / "ui")])
        for host, fine in (("127.0.0.1", True), ("::1", True), ("192.0.2.9", True), ("a.invalid", True), ("tester@a.invalid", True),
                           ("frame", False), ("frame.local", False), ("192.168.1.9", False), ("fe80::1%wlan0", False)):
            self.assertIs(sandbox.headset_guard.harmless(host), fine, host)
        self.assertEqual(sandbox.headset_calls(), "")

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
