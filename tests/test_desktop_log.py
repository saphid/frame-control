"""Desktop diagnostics survive server restarts, including a failed restart."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

UI = Path(__file__).resolve().parent.parent / 'ui'
sys.path.insert(0, str(UI))
import server  # noqa: E402


class DesktopLog(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.log = Path(folder.name) / 'server.log'
        self.env = {'FRAME_CONTROL_APP': '1', 'FRAME_CONTROL_LOG': str(self.log),
                    'FRAME_CONTROL_DATA_DIR': folder.name, 'FRAME_CONTROL_SERVER_WAIT': '0.1',
                    'FRAME_ALIAS': 'desktop-test.invalid'}
        self.tail = b'recent error\n' * 5100 + b'--- starting again ---\n'
        with self.log.open('wb') as f:
            f.seek(2 * 1024 * 1024)
            f.write(self.tail)

    def start(self):
        with self.log.open('ab') as out:
            return subprocess.run([sys.executable, '-I', '-u', str(UI / 'server.py'), '--port', '0',
                                   '--exit-on-eof'], env={**os.environ, **self.env}, stdin=subprocess.DEVNULL,
                                  stdout=out, stderr=out, timeout=30).returncode

    def test_restart_keeps_recent_errors_and_appends_startup(self):
        self.assertEqual(self.start(), 0)
        self.assertLess(self.log.stat().st_size, 1024 * 1024)
        self.assertIn(self.tail, self.log.read_bytes())
        self.assertIn(b'Frame Control on ', self.log.read_bytes().split(self.tail)[-1])

    def test_losing_server_does_not_trim_active_log(self):
        with server.frame_devices.file_lock(self.log.parent / 'server.lock'):
            before = self.log.read_bytes()
            self.assertEqual(self.start(), 1)
            self.assertTrue(self.log.read_bytes().startswith(before))
            self.assertIn(b'already running', self.log.read_bytes()[len(before):])

    def trim(self, output=None):
        with (output or self.log).open('ab') as out, mock.patch.dict(os.environ, self.env):
            fstat, seek = os.fstat, os.lseek
            with mock.patch.object(os, 'fstat', lambda fd: fstat(out.fileno() if fd in (1, 2) else fd)), \
                    mock.patch.object(os, 'lseek', lambda fd, *args: seek(out.fileno(), *args)):
                server.trim_desktop_log()

    def test_exact_limit_and_smaller_logs_are_unchanged(self):
        for size in (0, 1234, 1024 * 1024):
            data = b'x' * size
            self.log.write_bytes(data)
            self.trim()
            self.assertEqual(self.log.read_bytes(), data)

    def test_only_a_bounded_tail_is_read_even_for_a_large_log(self):
        with self.log.open('r+b') as f:
            f.seek(16 * 1024 * 1024)
            f.write(self.tail)
        with self.log.open('r+b', buffering=0) as file:
            log = mock.Mock(wraps=file)
            with mock.patch.object(server, 'open', return_value=contextlib.nullcontext(log), create=True):
                self.trim()
            log.read.assert_called_once_with(256 * 1024)
        self.assertEqual(self.log.stat().st_size, 256 * 1024)
        self.assertTrue(self.log.read_bytes().endswith(self.tail))

    def test_an_append_during_the_read_cancels_cleanup(self):
        before = self.log.read_bytes()
        with self.log.open('r+b', buffering=0) as file:
            def read(size):
                tail = file.read(size)
                with self.log.open('ab') as writer:
                    writer.write(b'late error')
                return tail

            log = mock.Mock(wraps=file, read=read)
            with mock.patch.object(server, 'open', return_value=contextlib.nullcontext(log), create=True):
                self.trim()
        self.assertEqual(self.log.read_bytes(), before + b'late error')

    def test_unrelated_output_and_non_desktop_launch_leave_log_alone(self):
        before = self.log.read_bytes()
        self.trim(self.log.with_name('other.log'))
        self.assertEqual(self.log.read_bytes(), before)
        self.env['FRAME_CONTROL_APP'] = '0'
        self.trim()
        self.assertEqual(self.log.read_bytes(), before)

    def test_hard_link_does_not_shorten_another_file(self):
        other = self.log.with_name('other.log')
        os.link(self.log, other)
        before = other.read_bytes()
        self.trim()
        self.assertEqual(other.read_bytes(), before)

    @unittest.skipIf(os.name == 'nt', 'symlinks may require elevated privileges')
    def test_symlink_target_is_untouched(self):
        other = self.log.rename(self.log.with_name('other.log'))
        self.log.symlink_to(other)
        before = other.read_bytes()
        self.trim()
        self.assertEqual(other.read_bytes(), before)

    def test_cleanup_failure_leaves_diagnostics_for_next_start(self):
        before = self.log.read_bytes()
        with mock.patch.object(server, 'open', side_effect=PermissionError, create=True):
            self.trim()
        self.assertEqual(self.log.read_bytes(), before)
        self.trim()
        self.assertTrue(self.log.read_bytes().endswith(self.tail))
