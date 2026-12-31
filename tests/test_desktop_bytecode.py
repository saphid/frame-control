"""Desktop Python import caches in relocated, source-preserving resources."""
import sandbox  # noqa: F401
import importlib.util
import json
import marshal
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PYTHON = [sys.executable, '-I', '-u', '-B', '-X', 'utf8']
COMPILER = ROOT / 'app/build/precompile-ui.py'


class DesktopBytecode(unittest.TestCase):
    def test_checked_hash_is_relocatable_and_stale_source_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            ui = Path(tmp) / 'ui'
            package = ui / 'apk_sources'
            package.mkdir(parents=True)
            (ui / 'server.py').write_text('raise RuntimeError')
            (ui / 'sample.py').write_text('from apk_sources import value')
            (package / '__init__.py').write_text('value = 1')
            (ui / '__pycache__').mkdir()
            (ui / '__pycache__/unrelated.pyc').write_bytes(b'ignore')
            cache = Path(tmp) / 'staged'
            version = '%s.%s' % sys.version_info[:2]
            cmd = PYTHON + ['-S', str(COMPILER), str(ui), str(cache)]
            mismatch = subprocess.run(cmd + ['0.0'], capture_output=True)
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertFalse(cache.exists())
            subprocess.run(cmd + [version], check=True)

            config = json.loads((ROOT / 'app/package.json').read_text())
            spec = next(e for e in config['build']['extraResources'] if e['from'] == 'build/deps/ui-bytecode')
            resources = Path(tmp) / 'Frame Control.app/Contents/Resources'
            installed = resources / 'ui'
            shutil.copytree(ui, installed, ignore=shutil.ignore_patterns('__pycache__'))
            for mask in spec['filter']:
                for file in cache.glob(mask):
                    dest = resources / spec['to'] / file.relative_to(cache)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, dest)
            self.assertEqual(len(list(installed.rglob('*.pyc'))), 2)
            for name in ('sample.py', 'apk_sources/__init__.py'):
                source = installed / name
                pyc = Path(importlib.util.cache_from_source(str(source)))
                data = pyc.read_bytes()
                self.assertEqual(data[4:8], b'\x03\x00\x00\x00')
                self.assertEqual(data[8:16], importlib.util.source_hash(source.read_bytes()))
                self.assertEqual(marshal.loads(data[16:]).co_filename, 'ui/' + name)

            def imported():
                code = """
import sys
sys.path.insert(0, sys.argv[1])
compiled = []
def observe(event, args):
    if event == 'compile' and args[1].startswith(sys.argv[1]):
        compiled.append(args[1])
sys.addaudithook(observe)
import sample
print(sample.value, len(compiled))
"""
                return subprocess.check_output(PYTHON + ['-c', code, str(installed)]).strip()

            self.assertEqual(imported(), b'1 0')
            source = installed / 'apk_sources/__init__.py'
            pyc = Path(importlib.util.cache_from_source(str(source)))
            data = pyc.read_bytes()
            before = source.stat()
            source.write_text('value = 2')  # same length and timestamp
            os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(imported(), b'2 1')
            self.assertEqual(pyc.read_bytes(), data)  # -B still prevents writes
            pyc.unlink()
            self.assertEqual(imported(), b'2 1')
            self.assertFalse(pyc.exists())
