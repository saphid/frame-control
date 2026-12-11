"""Bounded failure details at the real exception and outbox boundaries."""
import sandbox  # noqa: F401
import json
import subprocess
from unittest import mock

import test_flatpak
import test_telemetry
import frame_android
import frame_telemetry as tm
import server


class DiagnosticCodes(test_telemetry.Base):
    def setUp(self):
        super().setUp()
        tm.update_settings({'diagnostics': True})

    def details(self, event):
        self.assertNotRegex(json.dumps(event), r'private|98123764|10\.12\.14\.16|INSTALL_FAILED_|example\.org')
        props = event['properties'].copy()
        for field in tm.common():
            props.pop(field)
        if event['event'] == '$exception':
            self.assertEqual(props.pop('level'), 'diagnostics')
            self.assertEqual(props.pop('$exception_list')[0]['value'], props.pop('$exception_message'))
            props.pop('$exception_type')
            props.pop('where')
        else:
            self.assertEqual(event['event'], 'install_finished')
            self.assertEqual(props.pop('level'), 'usage')
            self.assertIsInstance(props.pop('seconds'), (int, float))
        return props

    def test_ssh_status_and_peer_come_from_the_failed_process(self):
        cases = (
            (255, 'Connection to private closed by remote host.', '255', 'closed_by_remote', 'session', 'remote', True),
            (-1, 'close - IO is still pending on closed socket. private', 'windows_minus_one', 'io_pending', 'unknown', 'unknown', True),
            (4294967295, 'close - IO is still pending on closed socket.', 'windows_minus_one', 'io_pending', 'unknown', 'unknown', True),
            (255, 'ssh: Could not resolve hostname private: unknown', '255', 'dns', 'resolve', 'unknown', True),
            (255, 'ssh: connect to host 10.12.14.16 port 22: Connection timed out', '255', 'timeout', 'connect', 'unknown', True),
            (255, 'private@private: Permission denied (publickey).', '255', 'key_refused', 'authenticate', 'unknown', True),
            (255, 'Host key verification failed.', '255', 'host_key', 'verify_host', 'unknown', True),
            (255, 'client_loop: send disconnect: Connection reset by peer', '255', 'reset', 'session', 'unknown', True),
            (255, 'ssh_dispatch_run_fatal: Connection to private port 22: Connection aborted', '255', 'transport_fatal', 'unknown', 'unknown', True),
            (255, 'Received disconnect from private port 22:11: Bye', '255', 'sshd_disconnect', 'session', 'remote', True),
            (255, 'Received disconnect from private port 22:2: Too many authentication failures', '255',
             'sshd_disconnect', 'authenticate', 'remote', True),
            (255, '', '255', 'silent_exit', 'unknown', 'unknown', True),
        )
        for code, text, bucket, kind, stage, peer, marked in cases:
            with self.subTest(kind=kind, code=code):
                tm._seen_errors.clear()
                cause = server.openssh_failure('ssh', subprocess.CompletedProcess([], code, '', text))
                error = server.Failure('private wrapper 98123764')
                error.__cause__ = cause
                tm.diagnostic('POST /api/panels open', error)
                props = self.details(self.queued()[-1])
                category = props.pop('error_category')
                if stage in ('authenticate', 'verify_host'):
                    self.assertEqual(category, 'frame_auth')
                self.assertEqual(props, dict(link_failed=marked, ssh_exit_class=bucket, drop_kind=kind,
                                             ssh_stage=stage, closed_by=peer))

    def test_stdout_cannot_claim_a_remote_close_and_no_consent_queues_nothing(self):
        error = server.openssh_failure('ssh', subprocess.CompletedProcess([], 255, 'Connection to private closed by remote host.', ''))
        tm.diagnostic('POST /api/comfort cancel', error)
        props = self.details(self.queued()[0])
        self.assertIs(props['link_failed'], False)
        self.assertEqual(props['closed_by'], 'unknown')
        self.assertNotEqual(props.get('drop_kind'), 'silent_exit')
        tm.update_settings({'diagnostics': False})
        tm.diagnostic('POST /api/panels open', error)
        self.assertEqual(self.queued(), [])

    def run_flatpak(self, replies):
        with mock.patch.object(server, 'ssh', side_effect=replies):
            started = server.flatpak({'id': 'org.private.App', 'action': 'install'})
            return test_flatpak.wait_job(started['job'])['error']

    def test_flatpak_probe_is_not_proof_of_a_missing_app(self):
        cases = (
            ([server.Failure('Unable to load summary from remote private')], 'not_run', 'remote_add', 'remote_unavailable'),
            (['FRAME_FLATPAK_CHECK=unknown', server.Failure('Nothing matches org.private.App in remote flathub')], 'unknown', 'install', 'no_match'),
            (['FRAME_FLATPAK_CHECK=unknown', server.Failure('private INSTALL_FAILED_PRIVATE')], 'unknown', 'install', 'other'),
            (['FRAME_FLATPAK_CHECK=aarch64', server.Failure('Timed out fetching private')], 'aarch64', 'install', 'timeout'),
        )
        for replies, arch, stage, reason in cases:
            with self.subTest(reason=reason):
                before = len(self.queued())
                self.assertIn('private', self.run_flatpak(replies))
                usage, diagnostic = self.queued()[before:]
                props = self.details(usage)
                category = props.pop('error_category')
                self.assertEqual(props, dict(kind='flatpak', ok=False, arch_check=arch, flatpak_stage=stage))
                self.assertEqual(self.details(diagnostic), dict(error_category=category, link_failed=False,
                                 flatpak_reason=reason, arch_check=arch, flatpak_stage=stage))

    def test_flatpak_marked_link_beats_the_remote_message_and_wrong_arch_is_not_an_exception(self):
        cause = test_telemetry.link_error('Nothing matches private in remote flathub', server.Failure)
        self.run_flatpak(['FRAME_FLATPAK_CHECK=unknown', cause])
        self.assertEqual(self.details(self.queued()[1])['flatpak_reason'], 'link_failed')
        self.run_flatpak(['FRAME_FLATPAK_CHECK=x86_64_only'])
        self.assertEqual(len(self.queued()), 3)
        self.assertEqual(self.details(self.queued()[2]), dict(kind='flatpak', ok=False, arch_check='x86_64_only',
                         flatpak_stage='probe', error_category='flatpak_wrong_arch'))

    def test_interrupted_probe_and_consent_are_independent(self):
        cause = server.openssh_failure('ssh', subprocess.CompletedProcess([], 255, 'FRAME_FLATPAK_PROBING\n',
                                        'Connection to private closed by remote host.'))
        tm.update_settings({'usage': False})
        self.run_flatpak([cause])
        self.assertEqual(len(self.queued()), 1)
        self.assertEqual(self.details(self.queued()[0]), dict(error_category='frame_unreachable', link_failed=True,
                         ssh_stage='session', ssh_exit_class='255', closed_by='remote', drop_kind='closed_by_remote',
                         arch_check='unknown', flatpak_stage='probe', flatpak_reason='link_failed'))
        tm.update_settings({'usage': True, 'diagnostics': False})
        self.run_flatpak(['FRAME_FLATPAK_CHECK=unknown', server.Failure('No remote refs found for private')])
        self.assertEqual(len(self.queued()), 1)
        self.assertEqual(self.details(self.queued()[0]), dict(kind='flatpak', ok=False, error_category='other',
                         flatpak_stage='install', arch_check='unknown'))

    def test_probe_marker_survives_timeout_without_masking_a_silent_drop(self):
        marker = 'FRAME_FLATPAK_PROBING\n'
        cases = ((subprocess.TimeoutExpired(['ssh'], 45, output=marker.encode()), True, 'timeout'),
                 (subprocess.CompletedProcess([], 255, marker, ''), True, 'silent_exit'),
                 (subprocess.CompletedProcess([], 255, marker + 'private\n', ''), False, None))
        for result, marked, kind in cases:
            with self.subTest(kind=kind), mock.patch.object(server, 'LINK', None), \
                    mock.patch.object(server, 'repair_ssh_config', return_value=False), \
                    mock.patch.object(server.frame_host, 'run_ssh', side_effect=[result]):
                tm._seen_errors.clear()
                job = server.flatpak({'id': 'org.private.App', 'action': 'install'})
                self.assertTrue(test_flatpak.wait_job(job['job'])['error'])
                usage, failure = map(self.details, self.queued()[-2:])
                for props in (usage, failure):
                    self.assertEqual((props['flatpak_stage'], props['arch_check']), ('probe', 'unknown'))
                self.assertIs(failure['link_failed'], marked)
                self.assertEqual(failure.get('drop_kind'), kind)
                if marked:
                    self.assertEqual(failure['error_category'], 'frame_unreachable')

    def test_local_ssh_launch_errors_do_not_include_paths(self):
        with mock.patch.object(server, 'LINK', None), mock.patch.object(server.frame_host, 'run_ssh',
                side_effect=PermissionError(13, 'Permission denied', r'D:\private\Temp\private.tmp')):
            with self.assertRaises(OSError) as caught:
                server.panels_action({'action': 'open'})
            tm.diagnostic('POST /api/panels open', caught.exception)
            job = server.flatpak({'id': 'org.private.App', 'action': 'install'})
            self.assertTrue(test_flatpak.wait_job(job['job'])['error'])
        panel, usage, flatpak = map(self.details, self.queued())
        self.assertEqual(usage['flatpak_stage'], 'remote_add')
        self.assertEqual(usage['error_category'], 'ssh_start_failed')
        for props in (panel, flatpak):
            self.assertEqual(props['ssh_exit_class'], 'none')
            self.assertIs(props['link_failed'], False)
            self.assertNotEqual(props['error_category'], 'frame_auth')

    def test_only_known_apk_installer_codes_can_enter_usage(self):
        tm.update_settings({'diagnostics': False})
        for kind in ('title', 'steam', 'apk'):
            tm.install_finished(kind, False, error=RuntimeError('INSTALL_FAILED_PRIVATE_PROJECT.txt'))
        tm.install_finished('apk', False, error=RuntimeError('Failure [INSTALL_FAILED_INVALID_APK]'))
        events = self.queued()
        self.assertEqual([event['event'] for event in events], ['install_finished'] * 4)
        self.assertEqual([event['properties'].get('installer_code') for event in events],
                         [None, None, None, 'INSTALL_FAILED_INVALID_APK'])
        self.assertNotIn('PRIVATE_PROJECT', json.dumps(events))

    def test_failed_steam_ssh_request_does_not_include_an_app_id_or_key_filename(self):
        tm.update_settings({'diagnostics': False})
        error = server.openssh_failure('ssh', subprocess.CompletedProcess([], 255, '',
            'Identity file /tmp/INSTALL_FAILED_PRIVATE_PROJECT.key\nprivate@private: Permission denied (publickey).'))
        with mock.patch.object(server, 'ssh', side_effect=error), self.assertRaises(server.Failure):
            server.steam({'action': 'install', 'appid': '98123764'})
        event, = self.queued()
        self.assertEqual(set(event['properties']) - set(tm.common()), {'level', 'kind', 'ok', 'error_category'})
        self.assertNotRegex(json.dumps(event), 'PRIVATE_PROJECT|98123764')

    def test_local_access_denial_is_not_a_missing_app_or_a_login_error(self):
        meta = subprocess.CompletedProcess([], 0, json.dumps({'package': 'org.private.App', 'instance': 98123764}), '')
        for stage, replies in (('lookup', []), ('app_and_data', [meta, meta, subprocess.CompletedProcess([], 0, '', '')])):
            with self.subTest(stage=stage), mock.patch.object(server, 'LINK', None), \
                    mock.patch.object(server.frame_host, 'run_ssh', side_effect=replies + [
                        PermissionError(13, 'Access is denied', r'D:\private\Temp\private.tmp')]):
                tm._seen_errors.clear()
                with self.assertRaises(server.Failure) as caught:
                    server.android({'package': 'org.private.App', 'action': 'remove'})
                tm.diagnostic('POST /api/android remove', caught.exception)
                props = self.details(self.queued()[-1])
                self.assertEqual(props['error_category'], 'ssh_start_failed')
                self.assertEqual((props['remove_stage'], props['ssh_exit_class'], props['link_failed']),
                                 (stage, 'none', False))

    def test_removal_preserves_marked_lookup_and_truncated_stderr_evidence(self):
        with mock.patch.object(server, 'LINK', None), mock.patch.object(server.frame_host, 'run_ssh', side_effect=[
                subprocess.CompletedProcess([], 4294967295, '', 'Connection to private closed by remote host.'),
                subprocess.CompletedProcess([], 1, '', "rm: cannot remove 'private': Permission denied\n" +
                                            'private' * 110 + ' Permission denied')]):
            with self.assertRaises(server.Failure) as caught:
                server.android({'package': 'org.private.App', 'action': 'remove'})
            tm.diagnostic('POST /api/android remove', caught.exception)
            with self.assertRaises(frame_android.FrameError) as caught:
                server.frame_titles.ssh('delete')
            self.assertNotIn('rm:', str(caught.exception))
            tm.diagnostic('POST /api/titles remove', caught.exception)
        lookup, denied = map(self.details, self.queued())
        self.assertEqual((lookup['remove_stage'], lookup['cleanup_result'], lookup['closed_by'], lookup['ssh_exit_class']),
                         ('lookup', 'link_failed', 'remote', 'windows_minus_one'))
        self.assertEqual((denied['error_category'], denied['cleanup_result'], denied['ssh_exit_class']),
                         ('frame_fs_permission', 'denied', 'other'))

    def test_cleanup_failure_is_classified_only_on_removal(self):
        error = frame_android.FrameError('sh: podman: command not found: private')
        error.remove_stage = 'app_and_data'
        tm.diagnostic('POST /api/android remove', error)
        self.assertEqual(self.details(self.queued()[0]), dict(error_category='lepton', remove_stage='app_and_data',
                         link_failed=False, cleanup_result='unshare_unavailable'))
        tm.diagnostic('POST /api/titles remove', server.Failure("rm: cannot remove 'private': Permission denied"))
        self.assertEqual(self.details(self.queued()[1]), dict(error_category='frame_fs_permission', link_failed=False,
                         cleanup_result='denied'))

    def test_untagged_or_invalid_metadata_is_not_copied(self):
        error = server.Failure('private')
        error.ssh_exit_class = 'private'
        error.remove_stage = 'private'
        error.__cause__ = error
        tm.diagnostic('POST /api/android remove', error)
        self.assertEqual(self.details(self.queued()[0]), {'link_failed': False, 'error_category': 'other'})
        tm.install_finished('flatpak', False, 1, error, diagnose=False, arch_check='private', flatpak_stage=['private'],
                            flatpak_id='org.private.App', extra='private')
        self.assertEqual(self.details(self.queued()[1]), dict(kind='flatpak', ok=False, error_category='other'))

    def test_remove_distinguishes_remote_rm_from_ssh_authentication(self):
        message = "rm: cannot remove '/private/compatdata/98123764': Permission denied"
        self.assertEqual(tm.categorize(message)[0], 'frame_auth')
        for keep, marked in ((True, False), (False, True)):
            with self.subTest(keep=keep):
                error = frame_android.FrameError(message)
                if marked:
                    frame_android.frame_host.link_failure(error)
                with mock.patch.object(server, 'ensure_master'), mock.patch.object(frame_android, '_meta_or_fail',
                        return_value={'instance': 98123764, 'shortcut': None}), mock.patch.object(frame_android, 'stop'), \
                        mock.patch.object(frame_android, 'ssh', side_effect=error), self.assertRaises(server.Failure) as caught:
                    server.android({'package': 'org.private.App', 'action': 'remove', 'keepData': keep})
                tm.diagnostic('POST /api/android remove', caught.exception)
                props = self.details(self.queued()[-1])
                self.assertEqual(props['remove_stage'], 'app_files' if keep else 'app_and_data')
                self.assertEqual(props['cleanup_result'], 'link_failed' if marked else 'denied')
                self.assertEqual(props['error_category'], 'frame_auth' if marked else 'frame_fs_permission')
