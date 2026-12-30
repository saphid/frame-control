"""Status detail over loopback with stubbed SSH and synthetic headset probes."""
import sandbox  # noqa: F401
import contextlib
import io
import json
from pathlib import Path
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_mcp as mcp
import frame_status
import server


class StatusDetail(unittest.TestCase):
    def test_status_route(self):
        with contextlib.ExitStack() as stack:
            ssh = stack.enter_context(mock.patch.object(server, 'ssh'))
            stack.enter_context(mock.patch.object(server, 'LINK', None))
            stack.enter_context(mock.patch.object(server.Handler, 'log_message'))
            stack.enter_context(mock.patch.object(server.frame_telemetry, 'frame_seen'))
            stack.enter_context(mock.patch.dict(server.frame_report.frame))
            httpd = stack.enter_context(server.LoopbackServer(('127.0.0.1', 0), server.Handler))
            thread = threading.Thread(target=httpd.serve_forever, args=(.01,), daemon=True)
            thread.start()
            stack.callback(thread.join)
            stack.callback(httpd.shutdown)
            client = mcp.Client('http://127.0.0.1:%d' % httpd.server_port, server.UI_KEY)

            ssh.return_value = '{"games": [], "battery": null, "os": {"headset": "private"}}'
            helper = Path(frame_status.__file__).read_text(encoding='utf-8')
            for args, command in [({}, 'python3 -'), ({'detail': 'full'}, 'python3 -'),
                                  ({'detail': 'basic'}, 'python3 - --basic')]:
                with self.subTest(args=args):
                    ssh.reset_mock()
                    result = mcp.call(client, 'status', args)
                    self.assertEqual(json.loads(result['content'][0]['text']), {'games': [], 'battery': None, 'os': {}})
                    ssh.assert_called_once_with(command, stdin=helper, timeout=20)

            ssh.reset_mock()
            for invalid in ('', 'fast', 1, None):
                with self.subTest(detail=invalid), self.assertRaises(ValueError):
                    mcp.call(client, 'status', {'detail': invalid})
            ssh.assert_not_called()

    def test_basic_only_skips_performance(self):
        def probe(*args):
            with mock.patch.object(sys, 'argv', ['-', *args]), contextlib.redirect_stdout(io.StringIO()) as buf:
                frame_status.main()
            return json.loads(buf.getvalue())

        with contextlib.ExitStack() as stack:
            for name in ('os_release', 'uptime', 'battery', 'power_source', 'disk', 'memory',
                         'max_temp', 'thermal_alerts', 'wifi', 'ip_addr', 'volume', 'port_listening',
                         'flatpaks', 'comfort_active'):
                stack.enter_context(mock.patch.object(frame_status, name, return_value=None))
            stack.enter_context(mock.patch.object(frame_status, 'process_names', return_value={'vrserver'}))
            stack.enter_context(mock.patch.object(frame_status, 'games', return_value=[{'appid': '42'}]))
            stack.enter_context(mock.patch.object(frame_status.socket, 'gethostname', return_value='fake'))
            stack.enter_context(mock.patch.object(frame_status.time, 'time', return_value=1))
            sample = stack.enter_context(mock.patch.object(frame_status, 'performance', return_value={'cpuPercent': 5}))
            full = probe()
            sample.assert_called_once_with()
            self.assertEqual(full['performance'], {'cpuPercent': 5})
            sample.reset_mock()
            self.assertEqual(probe('--basic'), {**full, 'performance': None})
            sample.assert_not_called()
            self.assertEqual((full['flatpaks'], full['flatpaksKnown']), ([], False))
            with mock.patch.object(frame_status, 'flatpaks', return_value=[]):
                self.assertEqual(probe('--basic'), {**full, 'performance': None, 'flatpaksKnown': True})
