"""scripts/e2e.sh --split, with a stand-in docker: every module runs, and either half can fail it."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCKER = """#!/bin/sh
case "$*" in *"python3 -m unittest"*)
  echo "RAN $*"
  case "$*" in *"-p $FAIL_PROJECT "*) exit 1;; esac;;
esac
exit 0
"""


@unittest.skipUnless(sys.platform == "linux" and shutil.which("zsh"), "scripts/e2e.sh needs Linux and zsh")
class Split(unittest.TestCase):
    def split(self, failing="none"):
        with tempfile.TemporaryDirectory() as tmp:
            docker = Path(tmp) / "docker"
            docker.write_text(DOCKER)
            docker.chmod(0o755)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("FAKEFRAME_", "FRAMEY_AUDIT_"))}
            return subprocess.run([str(ROOT / "scripts/e2e.sh"), "--split"], capture_output=True, text=True, timeout=60,
                                  env={**env, "PATH": f"{tmp}:{env['PATH']}", "FAIL_PROJECT": failing})

    def test_every_module_runs_once(self):
        out = self.split()
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        ran = [word for line in out.stdout.splitlines() if "RAN " in line
               for word in line.split() if word.startswith("test_")]
        self.assertEqual(sorted(ran), sorted(p.stem for p in (ROOT / "tests/e2e").glob("test_*.py")))

    def test_a_failure_in_either_half_fails_the_run(self):
        for half in ("fakeframe-e2e-framey", "fakeframe-e2e-rest"):
            with self.subTest(half=half):
                self.assertNotEqual(self.split(half).returncode, 0)


if __name__ == "__main__":
    unittest.main()
