"""Exercise VR-only dashboard requests over the authenticated loopback HTTP API."""
import sandbox  # noqa: F401
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_headset_metrics
import server


class Dashboard(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.flag = Path(home.name) / '.local/share/frame-control/headset/bar-shortcut.enabled'
        self.flag.parent.mkdir(parents=True)
        for mock in (patch.object(Path, 'home', return_value=Path(home.name)),
                     patch.object(server, 'HEADSET_RUNTIME', True), patch.object(server, 'UI_KEY', 'panel-test')):
            mock.start()
            self.addCleanup(mock.stop)
        self.httpd = server.LoopbackServer(('127.0.0.1', 0), server.Handler)
        self.addCleanup(self.httpd.server_close)
        threading.Thread(target=self.httpd.serve_forever, args=(.02,), daemon=True).start()
        self.addCleanup(self.httpd.shutdown)

    def request(self, path, body=None, key='panel-test', expected=200):
        conn = http.client.HTTPConnection('127.0.0.1', self.httpd.server_port, timeout=4)
        try:
            conn.request('GET' if body is None else 'POST', '/api/headset/' + path,
                         None if body is None else json.dumps(body), {'X-Frame-UI': key})
            response = conn.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, expected, data)
            return data
        finally:
            conn.close()

    def test_only_private_headset_runtime_can_use_the_controls(self):
        with patch.object(frame_headset_metrics, 'snapshot', return_value={'fans': []}) as read:
            for runtime, server_key, sent in [(False, 'panel-test', 'panel-test'), (True, '1', '1'),
                                              (True, 'panel-test', '')]:
                with patch.object(server, 'HEADSET_RUNTIME', runtime), patch.object(server, 'UI_KEY', server_key):
                    self.request('metrics', key=sent, expected=403)
                    self.request('shortcut', key=sent, expected=403)
                    self.request('shortcut', {'enabled': True}, key=sent, expected=403)
            self.assertFalse(self.flag.exists())
            read.assert_not_called()
            self.assertEqual(self.request('metrics'), {'fans': []})
            read.assert_called_once_with()
            read.side_effect = frame_headset_metrics.MetricsPaused('Metrics paused')
            self.assertEqual(self.request('metrics', expected=409)['error'], 'Metrics paused')

    def test_shortcut_is_off_by_default_and_changes_only_on_explicit_choice(self):
        self.assertEqual(self.request('shortcut'), {'enabled': False})
        for invalid in ({}, {'enabled': 1}, {'enabled': 'yes'}, {'enabled': None}):
            self.request('shortcut', invalid, expected=400)
        self.assertFalse(self.flag.exists())
        for enabled in (True, True, False, False):
            value = {'enabled': enabled}
            self.assertEqual(self.request('shortcut', value), value)
            self.assertEqual(self.flag.exists(), enabled)
            self.assertEqual(self.request('shortcut'), value)
