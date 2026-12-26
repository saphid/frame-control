"""The parallel CI test runner: nothing is dropped, and any failure fails the run."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/ci-server-tests.py"


class ParallelRunner(unittest.TestCase):
    def run_on(self, **modules):
        with tempfile.TemporaryDirectory() as tmp:
            for name, body in modules.items():
                (Path(tmp) / f"{name}.py").write_text("import os, unittest\n" + textwrap.dedent(body), encoding="utf-8")
            out = subprocess.run([sys.executable, str(SCRIPT), "--jobs", "2", "--start", tmp],
                                 cwd=ROOT, capture_output=True, text=True, timeout=120)
        return out.returncode, out.stdout + out.stderr

    GOOD = """
        class Good(unittest.TestCase):
            def test_one(self): pass
            def test_two(self): self.skipTest("not here")
        """
    # Named like a slow module, so it is cut into several batches.
    MANY = "class Many(unittest.TestCase): pass\n" + "".join(
        f"setattr(Many, 'test_{n}', lambda self: None)\n" for n in range(9))

    def test_runs_every_test_once(self):
        code, out = self.run_on(test_good=self.GOOD, test_publish_release=self.MANY)
        self.assertEqual(code, 0, out)
        self.assertIn("11 tests in 4 batches", out)
        self.assertIn("Ran 11 tests", out)
        self.assertIn("OK (skipped=1)", out)

    def test_a_module_or_class_that_skips_itself_is_not_missing(self):
        code, out = self.run_on(
            test_module="raise unittest.SkipTest('module')\n",
            test_class="class C(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls): "
                       "raise unittest.SkipTest('class')\n    def test_a(self): pass\n    def test_b(self): pass\n")
        self.assertEqual(code, 0, out)
        self.assertIn("Ran 3 tests", out)
        self.assertIn("OK (skipped=2)", out)

    def test_a_failure_an_import_error_and_a_dead_process_each_fail(self):
        for body, message in (
                ("class Bad(unittest.TestCase):\n    def test_x(self): self.fail('broken here')\n", "broken here"),
                ("import no_such_module\n", "no_such_module"),
                ("class Dies(unittest.TestCase):\n    def test_x(self): os._exit(0)\n", "did not run exactly once"),
                ("class SetUp(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls): raise OSError('no')\n"
                 "    def test_x(self): pass\n", "did not run exactly once")):
            with self.subTest(message=message):
                code, out = self.run_on(test_good=self.GOOD, test_bad=body)
                self.assertEqual(code, 1, out)
                self.assertIn(message, out)

    def test_two_tests_with_one_id_fail(self):
        code, out = self.run_on(test_twins="def make(body): return type('Twin', (unittest.TestCase,), {'test_x': body})\n"
                                           "One = make(lambda self: self.fail('hidden'))\nTwo = make(lambda self: None)\n")
        self.assertEqual(code, 1, out)
        self.assertIn("Tests share an id", out)

    def test_nothing_found_fails(self):
        self.assertEqual(self.run_on()[0], 1)


if __name__ == "__main__":
    unittest.main()
