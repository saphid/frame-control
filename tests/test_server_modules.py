"""Verify modular server backend direct imports, server.* re-exports, and monkeypatch compatibility."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "ui"
if str(UI) not in sys.path:
    sys.path.insert(0, str(UI))

import server  # noqa: E402
import server_android_adb  # noqa: E402
import server_input  # noqa: E402
import server_ssh  # noqa: E402


class StandaloneImports(unittest.TestCase):
    """Each split module imports and runs cleanly without importing `server`."""

    def test_direct_imports_work_without_loading_server(self):
        code = """
import sys
sys.path.insert(0, %r)
import server_ssh
import server_input
import server_android_adb

assert 'server' not in sys.modules
assert server_ssh.unreachable('Could not resolve hostname foo')
assert server_input.input_event({'key': 'a'}) == {'key': 'a'}
parsed = server_android_adb.parse_display(
    '@@pkgs\\npackage:com.example.app\\n@@size\\nPhysical size: 1920x1080\\n'
    '@@density\\nPhysical density: 320\\n@@font\\n1.25\\n'
)
assert parsed['packages'] == ['com.example.app']
assert parsed['physicalSize'] == '1920x1080'
assert parsed['physicalDensity'] == 320
assert parsed['fontScale'] == 1.25
assert server_android_adb._live_tunnels is server_ssh._live_tunnels
""" % (str(UI),)
        r = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=15,
        )
        self.assertEqual(r.returncode, 0, r.stderr)


class ReExportsAndSharedState(unittest.TestCase):
    """`server` re-exports all moved classes, helpers, and mutable containers identically."""

    def test_server_ssh_reexports(self):
        for name in (
            "Failure", "JobCancelled", "_CancelHandle", "UNREACHABLE", "unreachable", "error_body",
            "route", "working", "busy_thread", "agent_target", "ensure_master", "openssh_failure",
            "ssh", "repair_ssh_config", "strip_ansi", "terminal",
            "start_job", "cancel_job", "queue_job", "install_queue", "queue_action", "job_status",
            "fetch_file", "push_file", "transfer_local",
            "open_setup", "devices_post", "devices_get", "connection_state", "connection_route",
            "_jobs", "_jobs_lock", "_queue", "_queue_state", "_work", "_work_lock",
            "_route_lock", "_live_tunnels", "SSH", "MUX", "MUX_BASE",
        ):
            with self.subTest(symbol=name):
                self.assertIs(getattr(server, name), getattr(server_ssh, name))

    def test_server_input_reexports(self):
        for name in (
            "InputAgent", "TouchAgent", "_input", "_touch",
            "DESKTOP_BUS", "PASTE", "PASTE_CMD", "COPY", "COPY_CMD",
            "desktop_failure", "headset_clipboard", "clipboard",
            "input_event", "input_client", "kdeconnect_packages", "kdeconnect_stamp",
            "typed_in_kde", "pad_events", "remote_input", "reset_pad_route",
            "typing_seconds", "pad_status", "start_pad",
            "panels", "panel_target", "panel_capture", "touch_event", "remote_touch",
            "_kde_queue", "_kde_lock", "_pad_send_lock", "_kde_worker",
        ):
            with self.subTest(symbol=name):
                self.assertIs(getattr(server, name), getattr(server_input, name))

    def test_server_android_adb_reexports(self):
        for name in (
            "AdbTunnel", "PodmanShell", "ADB_PORTS", "SIZE_RE", "DENSITY_RANGE",
            "WIDTH_RANGE", "HEIGHT_RANGE", "FONT_RANGE", "KNOWN_LABELS",
            "_adb_lock", "_live_tunnels", "adb_path", "adb", "free_local_port",
            "android_shell", "DISPLAY_READ", "parse_display", "lepton_ports",
            "android_displays", "android_display",
        ):
            with self.subTest(symbol=name):
                self.assertIs(getattr(server, name), getattr(server_android_adb, name))


class MonkeypatchCompatibility(unittest.TestCase):
    """Monkeypatches on `server.*` propagate into the extracted modules and vice versa."""

    def test_patching_server_ssh_hooks_affects_server_input_and_adb(self):
        calls = []

        def fake_ssh(cmd, **kwargs):
            calls.append((cmd, kwargs))
            if "qdbus6" in cmd or "base64 -d" in cmd:
                return "copied via Klipper (5 chars)\n"
            return "LISTEN 0 128 127.0.0.1:5555 0.0.0.0:*\n@@podman\nlepton-0 5555\n@@meta\n"

        with mock.patch.object(server, "ssh", side_effect=fake_ssh):
            reply = server_input.clipboard({"text": "hello"})
            self.assertEqual(reply, {"message": "copied via Klipper (5 chars)"})
            ports, containers, _ = server_android_adb.lepton_ports()
            self.assertEqual(ports, [5555])
            self.assertEqual(containers, {5555: "lepton-0"})
        self.assertEqual(len(calls), 2)

    def test_patching_server_local_switches_android_shell(self):
        with mock.patch.object(server, "LOCAL", True):
            shell = server_android_adb.android_shell([5555], {5555: "lepton-0"})
            self.assertIsInstance(shell, server_android_adb.PodmanShell)
        with mock.patch.object(server, "LOCAL", False), \
             mock.patch.object(server_android_adb, "adb_path", return_value="/usr/bin/adb"):
            shell = server_android_adb.android_shell([5555], {5555: "lepton-0"})
            self.assertIsInstance(shell, server_android_adb.AdbTunnel)

    def test_patching_server_android_adb_hooks_via_server(self):
        fake_shell = mock.MagicMock()
        fake_shell.__enter__.return_value = fake_shell
        fake_shell.shell.return_value = (
            "@@pkgs\npackage:com.t3tools.t3code\n"
            "@@size\nPhysical size: 1920x1080\n"
            "@@density\nPhysical density: 320\n"
            "@@font\n1.0\n"
        )
        with mock.patch.object(server, "lepton_ports", return_value=([5555], {5555: "lepton-0"}, {"com.t3tools.t3code": "T3 Code"})), \
             mock.patch.object(server, "android_shell", return_value=fake_shell):
            res = server.android_displays()
        self.assertEqual(len(res["instances"]), 1)
        self.assertEqual(res["instances"][0]["port"], 5555)
        self.assertEqual(res["instances"][0]["labels"], {"com.t3tools.t3code": "T3 Code"})

    def test_patching_server_route_updates_both_namespaces(self):
        old_frame = server.FRAME
        old_opts = list(server.HOST_OPTS)
        try:
            with mock.patch.object(server._input, "stop"), \
                 mock.patch.object(server._touch, "stop"), \
                 mock.patch.object(server.macview, "retarget"):
                server.route("frame-mod-test", ["-o", "HostName=127.0.0.1"])
                self.assertEqual(server.FRAME, "frame-mod-test")
                self.assertEqual(server_ssh.FRAME, "frame-mod-test")
                self.assertEqual(server.HOST_OPTS, ["-o", "HostName=127.0.0.1"])
                self.assertEqual(server_ssh.HOST_OPTS, ["-o", "HostName=127.0.0.1"])
        finally:
            with mock.patch.object(server._input, "stop"), \
                 mock.patch.object(server._touch, "stop"), \
                 mock.patch.object(server.macview, "retarget"):
                server.route(old_frame, old_opts)

    def test_direct_submodule_monkeypatch_works_even_when_server_bound(self):
        with mock.patch.object(server_ssh, "ssh", return_value="direct-ok") as patched:
            with mock.patch.object(server_input, "headset_clipboard", return_value="clip-text"):
                self.assertEqual(server_input.clipboard({"read": True})["text"], "clip-text")
            self.assertEqual(server_android_adb.PodmanShell([5555], {5555: "c0"}).shell(5555, "true"), "direct-ok")
        patched.assert_called_once()

    def test_packaging_includes_split_server_modules(self):
        # check-resources.js REQUIRED
        r = subprocess.run(
            ["node", "-e", "const cr = require('./app/build/check-resources'); console.log(JSON.stringify(cr.REQUIRED));"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        required = set(json.loads(r.stdout))
        for rel in ("ui/server.py", "ui/server_ssh.py", "ui/server_input.py", "ui/server_android_adb.py"):
            self.assertIn(rel, required)

        # ios/scripts/make_frame_bundle.py glob
        sys.path.insert(0, str(ROOT / "ios" / "scripts"))
        import make_frame_bundle
        bundled = {str(p.relative_to(ROOT)) for p in make_frame_bundle.files()}
        for rel in ("ui/server.py", "ui/server_ssh.py", "ui/server_input.py", "ui/server_android_adb.py"):
            self.assertIn(rel, bundled)


if __name__ == "__main__":
    unittest.main()
