"""Frame Control in VR needs Chromium on the Frame, and installs it before the panel if it isn't there (#1107).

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
import frame_headset_runtime
import frame_macview
import frame_panels
import server

READS = ['python3 -', 'python3 - --check-browser']
INSTALL = 'flatpak install --user -y --noninteractive flathub org.chromium.Chromium'
OVERLAY = "'valve.steam.desktopgame.2001947813'"
UNGOOGLED = 'io.github.ungoogled_software.ungoogled_chromium'


@unittest.skipIf(os.name == 'nt', 'the checks run on the Frame (Linux)')
class HeadsetBrowser(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.calls = []  # every command sent to the Frame, in order
        self.flathub = lambda: self.add_browser('flatpak')  # what installing Chromium does
        self.tools = self.home / 'tools'
        self.tool('tools/python3', f'exec "{sys.executable}" "$@"')
        self.tool('tools/systemctl', 'echo "$*" >> "$HOME/systemctl.log"; [ -e "$HOME/open" ]')
        self.tool('tools/vrcmd', f'[ ! -e "$HOME/open" ] || echo "{OVERLAY}"')
        self.tool('tools/timeout', 'shift; exec "$@"')
        self.tool('tools/flatpak', '''
case "$1" in
    list)
        [ "$*" = "list --app --columns=application" ] || exit 2
        if [ -e "$HOME/ungoogled" ]; then echo io.github.ungoogled_software.ungoogled_chromium; fi
        if [ -e "$HOME/flatpak-chromium" ]; then echo org.chromium.Chromium; fi ;;
    remote-add) exit 0 ;;
    remote-info)
        if [ "$3" = --arch=aarch64 ] && [ -e "$HOME/arm-error" ]; then
            cat "$HOME/arm-error" >&2
            exit 1
        fi ;;
    *) exit 2 ;;
esac''')
        (self.home / 'os-release').write_text('VARIANT_ID=vr\n')

    def tool(self, name, script):
        path = self.home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('#!/bin/sh\n' + script + '\n')
        path.chmod(0o755)

    def add_browser(self, which):
        if which == 'ungoogled':
            (self.home / 'ungoogled').touch()
            return ['flatpak', 'run', UNGOOGLED]
        if which == 'xr':
            self.tool('chromium-xr/chrome', 'exit 0')
            return [str(self.home / 'chromium-xr/chrome')]
        if which == 'system':
            self.tool('usr-bin-chromium', 'exit 0')
            return [str(self.home / 'usr-bin-chromium')]
        (self.home / 'flatpak-chromium').touch()
        return ['flatpak', 'run', 'org.chromium.Chromium']

    def add_installation(self, *, supports_ungoogled=True):
        base = self.home / '.local/share/frame-control/headset'
        unit = self.home / '.config/systemd/user/frame-control-headset.service'
        receipt = {'managedBy': 'Frame Control', 'version': 'old'}
        if supports_ungoogled:
            receipt['supportsUngoogled'] = True
        for path, text in ((base / 'receipt.json', json.dumps(receipt)),
                           (base / 'bundle/ui/server.py', '# the installed version'),
                           (base / 'bundle/ui/frame_headset_runtime.py', '# the installed runtime'),
                           (base / 'profile/Preferences', '{}'), (unit, '[Unit]')):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.tool('.local/share/frame-control/headset/bundle/ui/local-bin/ssh', 'exit 1')
        return base

    def ssh(self, command, *, stdin=None, text=True, timeout=30):
        self.calls.append(command)
        if command.startswith('flatpak remote-add'):
            return subprocess.run(['/bin/sh', '-c', command], capture_output=True, text=True, check=True,
                                  timeout=timeout, env={'HOME': str(self.home), 'PATH': f'{self.tools}:{os.defpath}'}).stdout
        if command == INSTALL:
            self.flathub()
            return 'Installation complete.\n'
        if command not in READS:
            return '{"message": "changed"}'  # an upload, or the script that installs, opens or closes
        script = ("import platform; platform.machine = lambda: 'aarch64'\n" if command == READS[0] else '') + stdin
        for real, stand_in in (('/usr/bin/chromium', 'usr-bin-chromium'), ('/etc/os-release', 'os-release'),
                               ('/opt/steamvr/bin/linuxarm64/vrcmd', 'tools/vrcmd')):
            script = script.replace(real, str(self.home / stand_in))
        result = subprocess.run(['/bin/sh', '-c', command], input=script, capture_output=True, text=True,
                                timeout=timeout, env={**os.environ, 'HOME': str(self.home), 'PATH': str(self.tools)})
        if result.returncode:
            raise server.Failure(result.stderr.strip())
        return result.stdout

    def files(self):
        return {str(p.relative_to(self.home)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.home.rglob('*') if p.is_file() and p.name != 'systemctl.log'}

    def run_job(self, action):
        """The job the page follows, with the stages it showed. Telemetry is recorded, never sent."""
        stages, report = [], server._run_job
        def run(job, label, work, progress, cancel=None):
            def watched(show):
                return work(lambda stage, *a, **k: (stages.append(stage), show(stage, *a, **k)))
            report(job, label, watched if progress else work, progress, cancel)
        with patch.object(server, 'ssh', self.ssh), patch.object(server, '_run_job', run), \
                patch.object(frame_headset, 'bundle', return_value=b'bundle'), \
                patch.object(server.frame_telemetry, 'install_finished') as finished, \
                patch.object(server.frame_telemetry, 'diagnostic') as diagnostic:
            query = 'id=' + server.headset_action({'action': action, 'acknowledged': True})['job']
            deadline = time.monotonic() + 30
            while not server.job_status(query)['done'] and time.monotonic() < deadline:
                time.sleep(.02)
            return server.job_status(query), stages, finished, diagnostic

    def test_without_a_browser_every_start_installs_chromium_before_the_panel(self):
        for action in ('install', 'update', 'open'):
            with self.subTest(action=action):
                self.calls.clear()
                (self.home / 'flatpak-chromium').unlink(missing_ok=True)
                if action != 'install':
                    self.add_installation()
                job, stages, finished, _ = self.run_job(action)
                self.assertIsNone(job.get('error'))
                self.assertEqual(job['message'], 'Installed Chromium, which the panel needs. changed')
                self.assertEqual([c for c in self.calls if c in (*READS, INSTALL)], [*READS, INSTALL, READS[1]])
                changed = [i for i, c in enumerate(self.calls) if c.startswith(('umask', f'python3 - {action} '))]
                self.assertTrue(changed and min(changed) > self.calls.index(INSTALL), self.calls)
                self.assertRegex(stages[0], 'Installing Chromium')
                self.assertEqual(stages[1:], ['Starting the panel'])
                self.assertEqual((finished.call_args.args[:2], finished.call_args.kwargs),
                                 (('flatpak', True), {'flatpak_id': 'org.chromium.Chromium'}))

    def test_if_chromium_cannot_be_installed_the_panel_is_left_alone_and_the_page_says_why(self):
        self.add_installation()
        def offline():
            raise server.Failure('error: Unable to load summary from remote flathub')
        for flathub, said in ((offline, "Couldn't install Chromium, which the panel needs. The panel wasn't changed. "
                                        'error: Unable to load summary from remote flathub'),
                              (lambda: None, "Chromium was installed, but the panel can't find it on the Frame. ")):
            for action in ('update', 'open'):
                with self.subTest(said=said, action=action):
                    self.flathub = flathub
                    self.calls.clear()
                    before = self.files()
                    job, _, _, _ = self.run_job(action)
                    self.assertTrue(job['error'].startswith(said), job['error'])
                    self.assertFalse([c for c in self.calls if c.startswith(('umask', f'python3 - {action} '))])
                    self.assertEqual(self.files(), before)

    def test_an_unreachable_frame_is_reported_as_that(self):
        def asleep():
            raise server.Failure('ssh: connect to host frame port 22: Connection timed out')
        self.flathub = asleep
        job, _, _, _ = self.run_job('install')
        self.assertEqual(job['error'], server.unreachable('ssh: connect to host frame port 22: Connection timed out'))

    def test_chromium_is_not_downloaded_for_a_missing_panel(self):
        for action in ('update', 'open'):
            with self.subTest(action=action), patch.object(frame_headset, 'bundle', return_value=b'bundle'):
                self.calls.clear()
                frame_headset.change(self.ssh, action, self.fail)
                self.assertNotIn(READS[1], self.calls)

    def test_interrupted_update_blocks_both_starts_before_any_download(self):
        base = self.add_installation()
        (base / 'bundle').rename(base / 'old-interrupted')
        self.assertTrue(frame_headset.status(self.ssh)['managed'])
        for action in ('update', 'open'):
            with self.subTest(action=action):
                (self.home / 'flatpak-chromium').unlink(missing_ok=True)
                self.calls.clear()
                before = self.files()
                job, stages, finished, _ = self.run_job(action)
                self.assertEqual(self.calls, READS[:1])
                self.assertEqual(stages, [])
                finished.assert_not_called()
                self.assertEqual(self.files(), before)
                self.assertIn('Remove', job['error'])
                self.assertIn('Install & open', job['error'])

    def test_stopped_panel_needs_its_runtime_but_update_can_replace_it(self):
        base = self.add_installation()
        (base / 'bundle/ui/frame_headset_runtime.py').unlink()
        job, _, _, _ = self.run_job('open')
        self.assertEqual(self.calls, READS[:1])
        self.assertIn('Update', job['error'])
        job, _, _, _ = self.run_job('update')
        self.assertIsNone(job['error'])
        self.assertIn(INSTALL, self.calls)

    def test_remove_after_interrupted_update_leaves_a_clean_install_path(self):
        base = self.add_installation()
        (base / 'bundle').rename(base / 'old-interrupted')
        self.tool('tools/systemctl', 'exit 0')
        subprocess.run([sys.executable, '-', 'remove', 'fixture', 'none'],
                       input=frame_headset.APPLY.replace('/tmp/', str(self.home) + '/'),
                       text=True, capture_output=True, check=True, timeout=5,
                       env={'HOME': str(self.home), 'PATH': str(self.tools)})
        self.assertFalse(frame_headset.status(self.ssh)['panelFilesExist'])
        self.assertTrue((base / 'old-interrupted/ui/server.py').is_file())
        self.assertTrue((base / 'profile/Preferences').is_file())

    def test_install_refuses_even_one_existing_panel_path_before_checking_chromium(self):
        base = self.home / '.local/share/frame-control/headset'
        unit = self.home / '.config/systemd/user/frame-control-headset.service'
        for path in (base / 'bundle', base / 'receipt.json', unit, None):
            with self.subTest(path=path):
                if path is None:
                    self.add_installation()
                elif path.name == 'bundle':
                    path.mkdir(parents=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                self.calls.clear()
                job, _, _, _ = self.run_job('install')
                if path is not None:
                    path.rmdir() if path.is_dir() else path.unlink()
                self.assertEqual(self.calls, READS[:1])
                self.assertIn('Headset panel files already exist', job['error'])

    def test_ungoogled_avoids_install_for_all_panel_starts(self):
        browser = self.add_browser('ungoogled')
        for action in ('install', 'update', 'open'):
            with self.subTest(action=action):
                (self.home / 'flatpak-chromium').unlink(missing_ok=True)
                if action != 'install':
                    self.add_installation()
                self.calls.clear()
                job, stages, finished, _ = self.run_job(action)
                self.assertNotIn(INSTALL, self.calls)
                self.assertIsNone(job['error'])
                self.assertEqual(stages, [])
                finished.assert_not_called()
        with patch.object(Path, 'home', return_value=self.home):
            self.assertEqual(frame_headset_runtime.browser_profile(browser),
                             self.home / '.var/app' / UNGOOGLED / 'data/frame-headset')

    def test_ungoogled_on_an_older_panel_needs_update_not_another_browser(self):
        self.add_browser('ungoogled')
        self.add_installation(supports_ungoogled=False)
        job, _, _, _ = self.run_job('open')
        self.assertEqual(self.calls, READS)
        self.assertIn('Update', job['error'])
        job, _, _, _ = self.run_job('update')
        self.assertIsNone(job['error'])
        self.assertNotIn(INSTALL, self.calls)

    def test_ungoogled_requires_an_exact_installed_id(self):
        self.tool('tools/flatpak', f'echo {UNGOOGLED}.Debug; echo other.{UNGOOGLED}')
        self.assertIsNone(frame_headset.find_browser(self.ssh))

    def test_failed_browser_lookup_never_starts_an_install(self):
        self.add_installation()
        self.add_browser('flatpak')
        self.tool('tools/flatpak', f'echo {UNGOOGLED}; echo "Cannot read installation" >&2; exit 1')
        job, _, _, _ = self.run_job('open')
        self.assertEqual(self.calls, READS)
        self.assertIn('Chromium', job['error'])
        self.assertNotIn('Traceback', job['error'])

    def test_transient_arm_lookup_does_not_rule_out_chromium(self):
        self.add_installation()
        (self.home / 'arm-error').write_text('error: Unable to load summary from remote flathub\n')
        job, _, _, _ = self.run_job('open')
        self.assertIsNone(job['error'])
        self.assertIn(INSTALL, self.calls)

    def test_confirmed_missing_arm_ref_still_blocks_install(self):
        (self.home / 'arm-error').write_text('error: Nothing matches org.chromium.Chromium in remote flathub\n')
        job, _, _, _ = self.run_job('install')
        self.assertIn('no ARM64', job['error'])
        self.assertNotIn(INSTALL, self.calls)

    def test_exercise_without_installer_reports_missing_chromium(self):
        with patch.object(frame_headset, 'bundle', return_value=b'bundle'):
            with self.assertRaisesRegex(frame_headset.MissingPrerequisite, 'Chromium'):
                frame_headset.change(self.ssh, 'install')
        self.assertEqual(self.calls, READS)

    def test_each_browser_the_service_can_use_is_enough(self):
        runtime = (frame_headset.ROOT / 'ui/frame_headset_runtime.py').read_text(encoding='utf-8')
        # Last first: each one added is looked for before the ones already there.
        for which in ('ungoogled', 'flatpak', 'system', 'xr'):
            found = self.add_browser(which)
            with self.subTest(which=which), patch.object(frame_headset, 'bundle', return_value=b'bundle'):
                self.calls.clear()
                self.assertEqual(frame_headset.change(self.ssh, 'install', self.fail), {'message': 'changed'})
                self.assertEqual(self.calls[:2], READS)
                self.assertTrue(any(c.startswith('python3 - install ') for c in self.calls), self.calls)
                self.assertEqual(json.loads(self.ssh(READS[1], stdin=runtime)), {'browser': found})

    def test_switcher_uses_the_selected_flatpaks_own_profile(self):
        for apps, selected in (([UNGOOGLED], UNGOOGLED), ([UNGOOGLED, 'org.chromium.Chromium'], 'org.chromium.Chromium'),
                               ([UNGOOGLED + '.Debug'], None)):
            inventory = subprocess.CompletedProcess([], 0, '\n'.join(apps), '')
            with self.subTest(apps=apps), patch.object(Path, 'home', return_value=self.home), \
                    patch.object(Path, 'is_file', return_value=False), \
                    patch.object(frame_panels.subprocess, 'run', return_value=inventory), \
                    patch.object(frame_panels, 'HTTPServer'), \
                    patch.object(frame_panels.subprocess, 'Popen', side_effect=OSError('stop')) as launch:
                if not selected:
                    with self.assertRaises(frame_panels.MissingPrerequisite):
                        frame_panels.serve()
                    launch.assert_not_called()
                    continue
                with self.assertRaisesRegex(OSError, 'stop'):
                    frame_panels.serve()
                args = launch.call_args.args[0]
                self.assertEqual(args[:3], ['flatpak', 'run', selected])
                self.assertIn(f'--user-data-dir={self.home}/.var/app/{selected}/data/frame-panel-switcher', args)

    def test_viewer_uses_exact_id_and_its_own_profile(self):
        self.tool('tools/xprop', 'exit 0')
        select, marker, _ = frame_macview.LAUNCH.partition('log=/tmp/')
        self.assertTrue(marker)
        select += 'printf "%s\\n" "${cmd[@]}"'
        for inventory, selected in ((f'echo {UNGOOGLED}', UNGOOGLED),
                                    (f'echo {UNGOOGLED}; echo org.chromium.Chromium', 'org.chromium.Chromium'),
                                    (f'echo {UNGOOGLED}.Debug', None), (f'echo {UNGOOGLED}; exit 1', None)):
            with self.subTest(inventory=inventory):
                self.tool('tools/flatpak', '[ "$*" = "list --app --columns=application" ] || exit 1\n' + inventory)
                result = subprocess.run(['bash', '-s', '--', '1', 'about:blank', '800', '600', 'tag', 'mac-view'],
                                        input=select, text=True, capture_output=True, timeout=5,
                                        env={'HOME': str(self.home), 'PATH': f'{self.tools}:{os.defpath}'})
                if not selected:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn('--user-data-dir', result.stdout)
                    continue
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines()[:4], ['flatpak', 'run', selected,
                                 f'--user-data-dir={self.home}/.var/app/{selected}/data/frame-mac-view'])

    def test_an_open_panel_and_close_and_remove_need_no_browser_check(self):
        base = self.add_installation()
        (base / 'bundle').rename(base / 'old-interrupted')
        (self.home / 'open').touch()
        for action in ('open', 'close', 'remove'):
            with self.subTest(action=action):
                self.calls.clear()
                self.assertEqual(frame_headset.change(self.ssh, action), {'message': 'changed'})
                self.assertNotIn(READS[1], self.calls)


if __name__ == '__main__':
    unittest.main()
