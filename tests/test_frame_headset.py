"""Headset panel packaging, ownership checks and window targeting."""
import sandbox  # noqa: F401
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_headset
import frame_headset_runtime


class HeadsetBundle(unittest.TestCase):
    def test_bundle_is_deterministic_and_contains_the_local_ui(self):
        first = frame_headset.bundle()
        self.assertEqual(first, frame_headset.bundle())
        with tarfile.open(fileobj=io.BytesIO(first), mode='r:gz') as archive:
            names = set(archive.getnames())
        self.assertIn('ui/headset.html', names)
        self.assertIn('ui/frame_headset_runtime.py', names)
        self.assertIn('ui/server.py', names)
        self.assertIn('ui/local-bin/ssh', names)
        self.assertIn('ui/frame_backup_private.py', names)
        self.assertIn('ui/frame_existing.py', names)
        for name in ('stage.py', 'build.py', 'extract_romfs.py', 'android-frame.patch', 'LICENSE.nxnative'):
            self.assertIn('frame/nxnative/' + name, names)
        self.assertIn('ui/frame_nxnative.py', names)
        self.assertIn('ui/nxnative.js', names)
        for path in (frame_headset.ROOT / 'frame/nxnative/profiles').rglob('*'):
            if path.is_file():
                self.assertIn(path.relative_to(frame_headset.ROOT).as_posix(), names)
        self.assertIn('frame/love/package.py', names)
        self.assertIn('frame/love/README.md', names)
        self.assertIn('frame/love/clipboard.py', names)
        self.assertIn('frame/love/SDLClipboardHandler.java', names)
        self.assertIn('frame/love/LICENSE.SDL.txt', names)
        for filename in ('aarch64.gz', 'x86_64.gz', 'source.tar.gz', 'LICENSE.txt', 'GO-LICENSE.txt', 'README.md'):
            self.assertIn('ui/vendor/deckyfileserver-1.2.0/'+filename, names)
        for filename in ('aarch64.gz', 'x86_64.gz', 'main.py.gz', 'source.tar.gz', 'LICENSE.txt', 'README.md'):
            self.assertIn('ui/vendor/emuchievements-2.0.5/'+filename, names)
        for filename in ('aarch64.gz', 'main.py.gz', 'main.py', 'LICENSE.txt', 'README.md'):
            self.assertIn('ui/vendor/wine-cellar-0.2.1/'+filename, names)
        for filename in ('aarch64.gz', 'source.tar.gz', 'LICENSE.txt', 'GO-LICENSE.txt', 'README.md'):
            self.assertIn('ui/vendor/localsend-0.4.5/'+filename, names)
        self.assertIn('scripts/build-framey-fileserver.py', names)
        self.assertIn('scripts/build-framey-emuchievements.py', names)
        self.assertIn('ui/framey-compatibility.json', names)
        for name in ('aarch64.whl', 'x86_64.whl', 'LICENSE.txt'):
            self.assertIn('ui/vendor/psutil-7.2.2/'+name, names)
        self.assertFalse(any('\\' in name for name in names))
        self.assertFalse(any('__pycache__' in name for name in names))

    def test_game_builds_private_sources_and_keys_are_not_shipped(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            public = ['frame/nxnative/build.py', 'frame/nxnative/android-frame.patch',
                      'frame/nxnative/LICENSE.nxnative',
                      'frame/nxnative/profiles/01002B30028F6000/game.tsv',
                      'frame/nxnative/profiles/01002B30028F6000/dmsh_chain.h',
                      'frame/love/package.py', 'frame/love/README.md']
            private = ['frame/nxnative/game.apk', 'frame/nxnative/game.nxnative.zip',
                       'frame/nxnative/prod.keys', 'frame/nxnative/catalog.json',
                       'frame/nxnative/build/frame-inputs.json',
                       'frame/nxnative/build/modules.txt',
                       'frame/nxnative/build/romfs/main.lua',
                       'frame/nxnative/build/libdmhost.so',
                       'frame/nxnative/build/shader/vk/effect.spv',
                       'frame/love/game.apk', 'frame/love/catalog.json',
                       'frame/love/assets/game.love', 'frame/love/game/main.lua']
            for name in public + private:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('sentinel')
            with patch.object(frame_headset, 'ROOT', root):
                packed = frame_headset.bundle()
            with tarfile.open(fileobj=io.BytesIO(packed), mode='r:gz') as archive:
                self.assertEqual(set(archive.getnames()), set(public))

    def test_incompatible_device_is_rejected_before_upload(self):
        state = {'arch': 'x86_64', 'variant': 'vr'}
        calls = []
        def ssh(*args, **kwargs):
            calls.append(args)
            return json.dumps(state)
        with patch.object(frame_headset, 'bundle') as bundle:
            with self.assertRaisesRegex(ValueError, 'Steam Frame'):
                frame_headset.change(ssh, 'install')
            bundle.assert_not_called()
        self.assertEqual(len(calls), 1)

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_unowned_install_is_never_removed(self):
        with tempfile.TemporaryDirectory() as home:
            token = secrets.token_hex(12)
            result = subprocess.run([sys.executable, '-', 'remove', token, 'none'],
                                    input=frame_headset.APPLY, text=True, capture_output=True,
                                    env={**os.environ, 'HOME': home}, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('No Frame Control managed', result.stderr)


class HeadsetWindow(unittest.TestCase):
    def test_uses_only_its_marker_title(self):
        tree = ' 0x101 "Other panel"\n 0xabc "Frame Control VR [fc-headset]"\n'
        with patch.object(frame_headset_runtime, 'command', return_value=tree):
            self.assertEqual(frame_headset_runtime.panel_window(), '0xabc')
        with patch.object(frame_headset_runtime, 'command', return_value=' 0x101 "Other panel"'):
            self.assertIsNone(frame_headset_runtime.panel_window())

    def test_desktop_headset_panel_controls_lock_jobs_and_discard_stale_status(self):
        result = subprocess.run(
            ['node', str(Path(__file__).parent / 'page/headset_panel_controls.mjs')],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_status_and_change_reject_non_dict_or_incomplete_remote_json(self):
        for raw in ('[]', 'null', 'not-json'):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                frame_headset.status(lambda *a, **k: raw)
        with self.assertRaisesRegex(ValueError, 'Steam Frame'):
            frame_headset.change(lambda *a, **k: '{}', 'install')
        with self.assertRaisesRegex(ValueError, 'Invalid headset panel action'):
            frame_headset.change(lambda *a, **k: '{}', ['install'])
        replies = iter([json.dumps({'arch': 'aarch64', 'variant': 'vr'}), '[]'])
        with self.assertRaises(ValueError):
            frame_headset.change(lambda *a, **k: next(replies), 'close')

    def open_panel(self, message, *, invocation='0123456789abcdef0123456789abcdef', show_exit=0,
                   journal_exit=0, state='failed', status_exit=3, register=False, stale=False, restart=''):
        with tempfile.TemporaryDirectory() as home:
            base = Path(home) / '.local/share/frame-control/headset'
            base.mkdir(parents=True)
            (base / 'receipt.json').write_text('{"managedBy": "Frame Control"}', encoding='utf-8')
            if stale:
                (base / 'state.json').write_text('{"window": "0x1"}', encoding='utf-8')
            unit = Path(home) / '.config/systemd/user/frame-control-headset.service'
            unit.parent.mkdir(parents=True)
            unit.write_text('[Unit]\n', encoding='utf-8')
            bin_dir = Path(home) / 'bin'
            bin_dir.mkdir()
            (bin_dir / 'systemctl').write_text(
                '#!/bin/sh\n'
                'if [ -f "$HOME/journal-args" ]; then\n'
                '  case "$RESTART" in\n'
                '    failed) INVOCATION=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb;;\n'
                '    running) SERVICE_STATE=active STATUS_EXIT=0 REGISTER=yes;;\n'
                '  esac\n'
                'fi\n'
                'case "$2" in\n'
                'is-active)\n'
                '  if [ "$3" = --quiet ]; then exit "$STATUS_EXIT"; fi\n'
                '  if [ "$REGISTER" = yes ]; then touch "$STATE_FILE"; fi\n'
                '  if [ "$STATUS_EXIT" = 1 ]; then echo "Failed to connect to bus" >&2; fi\n'
                '  echo "$SERVICE_STATE"; exit "$STATUS_EXIT";;\n'
                'show) echo "$INVOCATION"; exit "$SHOW_EXIT";;\n'
                'esac\nexit 0\n')
            (bin_dir / 'journalctl').write_text(
                '#!/bin/sh\necho "$*" >> "$HOME/journal-args"\n'
                'if [ "$RESTART" = registered ]; then touch "$STATE_FILE"; fi\n'
                'case "$*" in *_SYSTEMD_INVOCATION_ID=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb*) MESSAGE="xprop failed";; esac\n'
                'while [ "$#" -gt 0 ] && [ "$1" != -n ]; do shift; done\n'
                'printf "%s\\n" "$MESSAGE" | tail -n "$2"\nexit "$JOURNAL_EXIT"\n')
            for tool in bin_dir.iterdir():
                tool.chmod(0o755)
            env = dict(os.environ, HOME=home, PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                       MESSAGE=message, INVOCATION=invocation, SHOW_EXIT=str(show_exit), JOURNAL_EXIT=str(journal_exit),
                       SERVICE_STATE=state, STATUS_EXIT=str(status_exit), REGISTER='yes' if register else 'no',
                       STATE_FILE=str(base / 'state.json'), RESTART=restart)
            result = subprocess.run([sys.executable, '-', 'open', secrets.token_hex(12), 'none'],
                                    input=frame_headset.APPLY.replace('/opt/steamvr/bin/linuxarm64/vrcmd', 'true'),
                                    text=True, capture_output=True, env=env, timeout=10)
            if stale:
                self.assertFalse((base / 'state.json').exists())
            args = Path(home) / 'journal-args'
            return result, args.read_text().split() if args.exists() else []

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_open_reports_why_the_service_stopped_instead_of_waiting_out_the_timeout(self):
        for message, reason in (
            ("xprop failed: [Errno 2] No such file or directory: 'xprop'", 'xprop failed. Check that xprop is installed on the Frame.'),
            ('xprop failed', 'xprop failed. Check that the Frame display session is running.'),
            ('The headset loopback server did not start', 'The headset loopback server did not start.'),
            ('The Frame Control browser window did not appear', 'The Frame Control browser window did not appear.'),
            ('SteamVR did not register the Frame Control panel', 'SteamVR did not register the Frame Control panel.'),
        ):
            with self.subTest(message=message):
                result, args = self.open_panel(message)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('_SYSTEMD_INVOCATION_ID=0123456789abcdef0123456789abcdef', args)
                self.assertIn('_TRANSPORT=stdout', args)
                self.assertEqual(result.stderr.splitlines()[-1], 'RuntimeError: The headset panel could not start: ' + reason)

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_open_discards_a_diagnosis_superseded_during_journal_lookup(self):
        message = 'Chromium is needed on the Frame to show the headset panel'
        for restart in ('registered', 'running'):
            with self.subTest(restart=restart):
                result, _ = self.open_panel(message, restart=restart)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('Asked SteamVR to show Frame Control', result.stdout)
        result, args = self.open_panel(message, restart='failed')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('Chromium', result.stderr)
        self.assertIn('_SYSTEMD_INVOCATION_ID=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', args)
        self.assertIn('could not start: xprop failed.', result.stderr)

    def assert_safe_stop(self, result):
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('SYNTHETIC_JOURNAL_SENTINEL', result.stdout + result.stderr)
        self.assertEqual(result.stderr.splitlines()[-1], 'RuntimeError: The headset panel could not start: '
                         'the user service stopped. Check the headset panel service log and try again.')

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_open_never_echoes_unknown_journal_text_or_guesses_from_fragments(self):
        for message in ('SYNTHETIC_JOURNAL_SENTINEL', 'xprop failed: SYNTHETIC_JOURNAL_SENTINEL',
                        'xprop failed\nSYNTHETIC_JOURNAL_SENTINEL', 'SYNTHETIC_JOURNAL_SENTINEL\nxprop failed', ''):
            with self.subTest(message=message):
                result, _ = self.open_panel(message, state='inactive')
                self.assert_safe_stop(result)
        result, _ = self.open_panel('xprop failed', journal_exit=1)
        self.assert_safe_stop(result)

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_open_never_looks_up_previous_invocations(self):
        for options in ({'invocation': ''}, {'invocation': 'invalid'}, {'invocation': '0' * 32}, {'show_exit': 1}):
            with self.subTest(options=options):
                result, args = self.open_panel('Chromium is needed on the Frame to show the headset panel', **options)
                self.assertEqual(args, [])
                self.assert_safe_stop(result)

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_open_waits_for_registration_when_status_is_inconclusive(self):
        for state, status_exit in (('', 1), ('failed', 1), ('unknown', 4), ('', 3), ('deactivating', 3), ('inactive', 0)):
            with self.subTest(state=state, status_exit=status_exit):
                result, args = self.open_panel('xprop failed', state=state, status_exit=status_exit, register=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('Asked SteamVR to show Frame Control', result.stdout)
                self.assertEqual(args, [])

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_a_state_file_left_by_a_power_off_does_not_hide_a_failed_start(self):
        result, _ = self.open_panel('Chromium is needed on the Frame to show the headset panel', stale=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('could not start: Chromium is needed on the Frame', result.stderr)

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_a_running_panels_state_file_is_kept_when_the_running_check_times_out(self):
        with tempfile.TemporaryDirectory() as home:
            base = Path(home) / '.local/share/frame-control/headset'
            base.mkdir(parents=True)
            (base / 'receipt.json').write_text('{"managedBy": "Frame Control"}', encoding='utf-8')
            (base / 'state.json').write_text('{"window": "0x1"}', encoding='utf-8')  # the live runtime's
            unit = Path(home) / '.config/systemd/user/frame-control-headset.service'
            unit.parent.mkdir(parents=True)
            unit.write_text('[Unit]\n', encoding='utf-8')
            bin_dir = Path(home) / 'bin'
            bin_dir.mkdir()
            # Running, but the user manager is slow to answer the first check (past its 10 s limit).
            (bin_dir / 'systemctl').write_text(
                f'#!/bin/sh\ncase "$*" in *is-active*) if [ "$3" = --quiet ] && [ ! -e {home}/slept ]; then '
                f'touch {home}/slept; sleep 11; fi; [ "$3" = --quiet ] || echo active; exit 0;; esac\nexit 0\n')
            (bin_dir / 'systemctl').chmod(0o755)
            env = {**os.environ, 'HOME': home, 'PATH': f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
            with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False) as script:
                script.write(frame_headset.APPLY.replace('/opt/steamvr/bin/linuxarm64/vrcmd', 'true'))
            try:
                result = subprocess.run([sys.executable, script.name, 'open', secrets.token_hex(12), 'none'],
                                        text=True, capture_output=True, env=env, timeout=40)
            finally:
                os.unlink(script.name)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((base / 'state.json').exists())

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_a_running_panels_state_file_is_kept_when_systemctl_cannot_reach_the_bus(self):
        with tempfile.TemporaryDirectory() as home:
            base = Path(home) / '.local/share/frame-control/headset'
            base.mkdir(parents=True)
            (base / 'receipt.json').write_text('{"managedBy": "Frame Control"}', encoding='utf-8')
            (base / 'state.json').write_text('{"window": "0x1"}', encoding='utf-8')  # the live runtime's
            unit = Path(home) / '.config/systemd/user/frame-control-headset.service'
            unit.parent.mkdir(parents=True)
            unit.write_text('[Unit]\n', encoding='utf-8')
            bin_dir = Path(home) / 'bin'
            bin_dir.mkdir()
            # Running, but the first check can't reach the user manager: systemctl exits 1, not 3.
            (bin_dir / 'systemctl').write_text(
                f'#!/bin/sh\ncase "$*" in *is-active*) if [ "$3" = --quiet ] && [ ! -e {home}/failed ]; then '
                f'touch {home}/failed; echo "Failed to connect to bus: Connection refused" >&2; exit 1; fi; '
                f'[ "$3" = --quiet ] || echo active; exit 0;; esac\nexit 0\n')
            (bin_dir / 'systemctl').chmod(0o755)
            env = {**os.environ, 'HOME': home, 'PATH': f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
            with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False) as script:
                script.write(frame_headset.APPLY.replace('/opt/steamvr/bin/linuxarm64/vrcmd', 'true'))
            try:
                result = subprocess.run([sys.executable, script.name, 'open', secrets.token_hex(12), 'none'],
                                        text=True, capture_output=True, env=env, timeout=20)
            finally:
                os.unlink(script.name)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((base / 'state.json').exists())

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_open_still_waits_while_the_service_runs(self):
        with tempfile.TemporaryDirectory() as home:
            base = Path(home) / '.local/share/frame-control/headset'
            base.mkdir(parents=True)
            (base / 'receipt.json').write_text('{"managedBy": "Frame Control"}', encoding='utf-8')
            unit = Path(home) / '.config/systemd/user/frame-control-headset.service'
            unit.parent.mkdir(parents=True)
            unit.write_text('[Unit]\n', encoding='utf-8')
            bin_dir = Path(home) / 'bin'
            bin_dir.mkdir()
            # The service is up and registers its panel a moment later.
            (bin_dir / 'systemctl').write_text(
                f'#!/bin/sh\ncase "$2" in start) (sleep 1; touch {base}/state.json) &;; is-active) echo active;; esac\nexit 0\n')
            (bin_dir / 'systemctl').chmod(0o755)
            env = {**os.environ, 'HOME': home, 'PATH': f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
            with tempfile.NamedTemporaryFile('w', suffix='.py', delete=False) as script:
                # vrcmd lives at an absolute path on the Frame; point it at a stand-in that succeeds.
                script.write(frame_headset.APPLY.replace('/opt/steamvr/bin/linuxarm64/vrcmd', 'true'))
            try:
                result = subprocess.run([sys.executable, script.name, 'open', secrets.token_hex(12), 'none'],
                                        text=True, capture_output=True, env=env, timeout=20)
            finally:
                os.unlink(script.name)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('Asked SteamVR to show Frame Control', result.stdout)

    @unittest.skipIf(os.name == 'nt', 'remote script runs on Linux')
    def test_probe_and_apply_guard_non_dict_receipt_and_state_json(self):
        with tempfile.TemporaryDirectory() as home:
            base = Path(home) / '.local/share/frame-control/headset'
            base.mkdir(parents=True)
            (base / 'receipt.json').write_text('[]', encoding='utf-8')
            (base / 'state.json').write_text('null', encoding='utf-8')
            unit = Path(home) / '.config/systemd/user/frame-control-headset.service'
            unit.parent.mkdir(parents=True)
            unit.write_text('[Unit]\n', encoding='utf-8')
            env = {**os.environ, 'HOME': home}
            probe = subprocess.run([sys.executable, '-'], input=frame_headset.PROBE,
                                   text=True, capture_output=True, env=env, timeout=10)
            self.assertEqual(probe.returncode, 0, probe.stderr)
            parsed = json.loads(probe.stdout)
            self.assertFalse(parsed['managed'])
            self.assertIsNone(parsed['version'])
            self.assertIsNone(parsed['window'])
            apply = subprocess.run([sys.executable, '-', 'remove', secrets.token_hex(12), 'none'],
                                   input=frame_headset.APPLY, text=True, capture_output=True, env=env, timeout=10)
            self.assertNotEqual(apply.returncode, 0)
            self.assertIn('No Frame Control managed', apply.stderr)

    def test_browser_command_wraps_missing_flatpak(self):
        with patch.object(Path, 'is_file', return_value=False), \
                patch.object(frame_headset_runtime.subprocess, 'run', side_effect=FileNotFoundError('no flatpak')):
            with self.assertRaisesRegex(frame_headset_runtime.RuntimeError_, 'Chromium'):
                frame_headset_runtime.browser_command()

    def test_command_uses_utf8_and_wraps_oserror_and_timeout(self):
        ok = unittest.mock.Mock(returncode=0, stdout='ok\n', stderr='')
        with patch.object(frame_headset_runtime.subprocess, 'run', return_value=ok) as run:
            self.assertEqual(frame_headset_runtime.command('xprop'), 'ok\n')
        self.assertEqual(run.call_args.kwargs.get('encoding'), 'utf-8')
        self.assertEqual(run.call_args.kwargs.get('errors'), 'replace')
        for exc in (FileNotFoundError('no xprop'), subprocess.TimeoutExpired('xprop', 5)):
            with self.subTest(exc=type(exc).__name__), \
                    patch.object(frame_headset_runtime.subprocess, 'run', side_effect=exc):
                with self.assertRaises(frame_headset_runtime.RuntimeError_):
                    frame_headset_runtime.command('xprop')

    def test_wait_for_server_retries_http_exception(self):
        import http.client

        class FakeResp:
            status = 200
            def read(self, n=-1):
                return b'[fc-headset]'
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                pass

        proc = unittest.mock.Mock()
        proc.poll.return_value = None
        responses = [http.client.BadStatusLine('bad'), FakeResp()]
        def fake_open(*a, **k):
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        with patch.object(frame_headset_runtime.urllib.request, 'urlopen', side_effect=fake_open), \
                patch.object(frame_headset_runtime.time, 'sleep'):
            frame_headset_runtime.wait_for_server(proc)
        self.assertEqual(responses, [])

    @unittest.skipIf(os.name == 'nt', 'os.killpg is POSIX only')
    def test_terminate_owned_ignores_process_lookup_race_and_bounds_kill_wait(self):
        proc = unittest.mock.Mock()
        proc.pid = 999999
        proc.poll.return_value = None
        with patch.object(frame_headset_runtime.os, 'killpg', side_effect=ProcessLookupError):
            frame_headset_runtime.terminate_owned(proc)
        waits = []
        def fake_wait(timeout=None):
            waits.append(timeout)
            if len(waits) == 1:
                raise subprocess.TimeoutExpired('proc', timeout)
            return 0
        proc.wait.side_effect = fake_wait
        with patch.object(frame_headset_runtime.os, 'killpg'):
            frame_headset_runtime.terminate_owned(proc, timeout=5)
        self.assertEqual(len(waits), 2)
        self.assertIsNotNone(waits[1])

    @unittest.skipIf(os.name == 'nt', 'POSIX executable bits')
    def test_serve_rejects_missing_or_non_executable_wrapper(self):
        with tempfile.TemporaryDirectory() as home:
            base = Path(home) / '.local/share/frame-control/headset'
            wrapper = base / 'bundle/ui/local-bin/ssh'
            with patch.object(frame_headset_runtime, 'BASE', base):
                with self.assertRaisesRegex(frame_headset_runtime.RuntimeError_, 'local-bin/ssh'):
                    frame_headset_runtime.serve()
                wrapper.parent.mkdir(parents=True)
                wrapper.write_text('#!/bin/sh\n')
                wrapper.chmod(0o644)
                with self.assertRaisesRegex(frame_headset_runtime.RuntimeError_, 'local-bin/ssh'):
                    frame_headset_runtime.serve()


if __name__ == '__main__':
    unittest.main()
