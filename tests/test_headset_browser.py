"""Frame Control in VR needs Chromium on the Frame: say so before anything there is changed (#1107).

The real status and browser checks run here in a throwaway home. The commands that would change the
Frame are only recorded, and systemctl, flatpak and vrcmd are stand-ins.
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_headset
import frame_panels
import server

SENTENCE = ('The panel needs Chromium on the Frame. Install it from Apps → Linux apps → Chromium, '
            'then try again. Nothing on the Frame was changed.')
READS = ['python3 -', 'python3 - --check-browser']
OVERLAY = "'valve.steam.desktopgame.2001947813'"


@unittest.skipIf(os.name == 'nt', 'the checks run on the Frame (Linux)')
class HeadsetBrowser(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.calls = []  # every command sent to the Frame, in order
        self.tools = self.home / 'tools'
        self.tool('tools/python3', f'exec "{sys.executable}" "$@"')
        self.tool('tools/systemctl', 'echo "$*" >> "$HOME/systemctl.log"; [ -e "$HOME/open" ]')
        self.tool('tools/vrcmd', f'[ ! -e "$HOME/open" ] || echo "{OVERLAY}"')
        self.tool('tools/flatpak', '[ "$*" = "info org.chromium.Chromium" ] && [ -e "$HOME/flatpak-chromium" ]')
        (self.home / 'os-release').write_text('VARIANT_ID=vr\n')

    def tool(self, name, script):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\n' + script + '\n')
        path.chmod(0o755)

    def add_browser(self, which):
        if which == 'xr':
            self.tool('chromium-xr/chrome', 'exit 0')
            return [str(self.home / 'chromium-xr/chrome')]
        if which == 'system':
            self.tool('usr-bin-chromium', 'exit 0')
            return [str(self.home / 'usr-bin-chromium')]
        (self.home / 'flatpak-chromium').touch()
        return ['flatpak', 'run', 'org.chromium.Chromium']

    def add_installation(self):
        base = self.home / '.local/share/frame-control/headset'
        unit = self.home / '.config/systemd/user/frame-control-headset.service'
        for path, text in ((base / 'receipt.json', '{"managedBy": "Frame Control", "version": "old"}'),
                           (base / 'bundle/ui/server.py', '# the installed version'),
                           (base / 'profile/Preferences', '{}'), (unit, '[Unit]')):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def ssh(self, command, *, stdin=None, text=True, timeout=30):
        self.calls.append(command)
        if command not in READS:
            return '{"message": "changed"}'  # an upload, or the script that installs, opens or closes
        script = ("import platform; platform.machine = lambda: 'aarch64'\n" if command == READS[0] else '') + stdin
        for real, stand_in in (('/usr/bin/chromium', 'usr-bin-chromium'), ('/etc/os-release', 'os-release'),
                               ('/opt/steamvr/bin/linuxarm64/vrcmd', 'tools/vrcmd')):
            script = script.replace(real, str(self.home / stand_in))
        result = subprocess.run(['/bin/sh', '-c', command], input=script, capture_output=True, text=True,
                                timeout=timeout, env={**os.environ, 'HOME': str(self.home), 'PATH': str(self.tools)})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def files(self):
        return {str(p.relative_to(self.home)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.home.rglob('*') if p.is_file() and p.name != 'systemctl.log'}

    def test_without_a_browser_every_start_is_refused_and_an_installation_is_left_alone(self):
        for action in ('install', 'update', 'open'):
            with self.subTest(action=action):
                self.calls.clear()
                if action != 'install':
                    self.add_installation()
                before = self.files()
                with patch.object(frame_headset, 'bundle') as bundle, \
                        self.assertRaises(frame_panels.MissingPrerequisite) as caught:
                    frame_headset.change(self.ssh, action)
                self.assertEqual((str(caught.exception), caught.exception.needs), (SENTENCE, 'chromium'))
                self.assertEqual(self.calls, READS)
                bundle.assert_not_called()
                self.assertEqual(self.files(), before)
        asked = set((self.home / 'systemctl.log').read_text().splitlines())
        self.assertEqual(asked, {'--user is-active frame-control-headset.service'})

    def test_each_browser_the_service_can_use_is_enough(self):
        # Last first: each one added is looked for before the ones already there.
        for which in ('flatpak', 'system', 'xr'):
            found = self.add_browser(which)
            for action in ('install', 'update', 'open'):
                with self.subTest(which=which, action=action), \
                        patch.object(frame_headset, 'bundle', return_value=b'bundle'):
                    self.calls.clear()
                    self.assertEqual(frame_headset.change(self.ssh, action), {'message': 'changed'})
                    self.assertEqual(self.calls[:2], READS)
                    self.assertTrue(any(c.startswith(f'python3 - {action} ') for c in self.calls), self.calls)
            runtime = (frame_headset.ROOT / 'ui/frame_headset_runtime.py').read_text(encoding='utf-8')
            self.assertEqual(json.loads(self.ssh(READS[1], stdin=runtime)), {'browser': found})

    def test_an_open_panel_and_close_and_remove_need_no_browser_check(self):
        self.add_installation()
        (self.home / 'open').touch()
        for action in ('open', 'close', 'remove'):
            with self.subTest(action=action):
                self.calls.clear()
                self.assertEqual(frame_headset.change(self.ssh, action), {'message': 'changed'})
                self.assertNotIn(READS[1], self.calls)

    def test_the_page_gets_the_sentence_and_no_error_report_is_sent(self):
        self.add_installation()
        for action in ('install', 'update', 'open'):
            with self.subTest(action=action), patch.object(server, 'ssh', self.ssh), \
                    patch.object(frame_headset, 'bundle', return_value=b'bundle'), \
                    patch.object(server.frame_telemetry, 'diagnostic') as diagnostic:
                query = 'id=' + server.headset_action({'action': action, 'acknowledged': True})['job']
                deadline = time.monotonic() + 30
                while not server.job_status(query)['done'] and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertEqual(server.job_status(query).get('error'), SENTENCE)
                diagnostic.assert_not_called()


if __name__ == '__main__':
    unittest.main()
