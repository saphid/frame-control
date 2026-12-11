"""Run the desktop page with local assets, synthetic tasks and no network."""
import sandbox
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


ROOT = Path(__file__).resolve().parents[1]


def activity_page():
    source = (ROOT / 'ui/index.html').read_text(encoding='utf-8')
    source = re.sub(r'(<(?:script src|link rel="stylesheet" href)=")/',
                    r'\1' + (ROOT / 'ui').as_uri() + '/', source)
    source = source.replace('<head>', '''<head>
        <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src file: 'unsafe-inline'; style-src file: 'unsafe-inline'; img-src data:">
        <script>window.fetch = () => new Promise(() => {});</script>''')
    scenario = (ROOT / 'tests/page/home_activity.js').read_text(encoding='utf-8')
    return source.replace('</body>', f'<script>{scenario}</script></body>')


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'requires headless Chromium')
class HomeActivityBrowser(unittest.TestCase):
    def test_background_tasks_follow_their_headset(self):
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / 'home.html'
            page.write_text(activity_page(), encoding='utf-8')
            result = run_browser([BROWSER, '--headless', '--no-first-run', '--disable-gpu',
                                  '--disable-background-networking', '--user-data-dir=' + folder + '/profile',
                                  '--dump-dom', '--virtual-time-budget=44000', page.as_uri() + '#home'])
        self.assertEqual(result.returncode, 0, result.stderr[-1600:])
        report = re.search(r'<output id="activity-result">([^<]*)</output>', result.stdout)
        self.assertIsNotNone(report, result.stderr[-1600:])
        self.assertEqual(html.unescape(report.group(1)), 'passed')
