"""Build optional import caches beside the desktop app's other staged resources."""
import importlib.util
from pathlib import Path
import py_compile
import sys


def precompile(ui, output, version):
    # Use only the host compiler. Both Linux architectures can use the same
    # CPython bytecode. A different runtime ignores incompatible tags/magic.
    if sys.implementation.name != 'cpython' or sys.version_info[:2] != version:
        raise SystemExit("Host Python does not match the bundled CPython")
    for folder in (ui, ui / 'apk_sources'):
        for source in sorted(folder.glob('*.py')):
            if source == ui / 'server.py':  # run directly, never loaded from a cache
                continue
            relative = source.relative_to(ui)
            cache = importlib.util.cache_from_source(str(output / relative))
            py_compile.compile(str(source), cfile=cache, dfile='ui/' + relative.as_posix(),
                               doraise=True, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)


if __name__ == '__main__':
    precompile(Path(sys.argv[1]), Path(sys.argv[2]), tuple(map(int, sys.argv[3].split('.')[:2])))
