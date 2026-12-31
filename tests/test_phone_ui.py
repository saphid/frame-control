"""The phone notifications page (tests/phone_ui.cjs, tests/iphone_ui.cjs), run under Node."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which('node'), 'Node runs the page module')
class PhoneCard(unittest.TestCase):
    def test_behavior(self):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(['node', '--test', *(str(root / 'tests' / f) for f in ('phone_ui.cjs', 'iphone_ui.cjs'))],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
