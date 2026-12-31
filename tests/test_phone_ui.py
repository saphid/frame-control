"""The phone notification cards and their shared controls, run under Node."""
import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which('node'), 'Node runs the page module')
class PhoneCard(unittest.TestCase):
    def test_behavior(self):
        root = Path(__file__).resolve().parents[1]
        files = ('phone_ui.cjs', 'iphone_ui.cjs', 'phone_consent.cjs')
        result = subprocess.run(['node', '--test', *(str(root / 'tests' / f) for f in files)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
