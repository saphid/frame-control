"""Exercise headset controls in an offline Chrome profile with simulated readings."""
import sandbox  # noqa: F401
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Linux headless Chrome required')
class DashboardBrowser(unittest.TestCase):
    def check_page(self, source):
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / 'dashboard.html'
            page.write_text(source, encoding='utf-8')
            run = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run',
                               '--disable-background-networking', '--window-size=1200,800',
                               '--user-data-dir=' + str(Path(folder) / 'profile'),
                               '--dump-dom', '--virtual-time-budget=3000', page.as_uri()])
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        result = re.search(r'<pre id="result">([^<]*)</pre>', run.stdout)
        self.assertIsNotNone(result, run.stderr[-2000:])
        self.assertEqual(html.unescape(result.group(1)), 'PASS')

    def dashboard(self):
        document = (ROOT / 'ui/headset.html').read_text(encoding='utf-8').split('refresh();refreshGames();')[0]
        document = document.replace('<head>', """<head><meta http-equiv="Content-Security-Policy"
            content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">""")
        return document + '</script>'

    def test_metrics_refresh_error_and_pause(self):
        fixture = (ROOT / 'tests/page/headset_metrics.html').read_text(encoding='utf-8')
        script = (ROOT / 'ui/headset-utilities.js').read_text(encoding='utf-8')
        self.check_page(self.dashboard() + fixture.replace('__METRICS_SCRIPT__', script))

    def test_shortcut_favourites_panel_reopen_and_store(self):
        self.check_page(self.dashboard() + (ROOT / 'tests/page/headset_plugins.html').read_text(encoding='utf-8'))
