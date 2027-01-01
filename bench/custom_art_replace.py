"""Compare custom artwork replacement payloads offline with the same script.

    python3 -B bench/custom_art_replace.py BASE_CHECKOUT
    python3 -B bench/custom_art_replace.py .

Each set_custom_artwork call runs its generated reader in a local Python child
with synthetic files and no APK. Count reader stdin and stdout, then check
the ordered PNGs passed to apply_library. Prepared bytes include the upload.
Other device calls are fakes. No rendering, network traffic or timing.
"""
import argparse
import hashlib
import json
from pathlib import Path
import random
import struct
import subprocess
import sys
import tempfile
from unittest.mock import patch
import zlib


def png(width, height, seed):
    rng = random.Random(seed)
    rows = b''.join(b'\0' + rng.randbytes(3 * width) for _ in range(height))
    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return art.PNG + art.chunk(b'IHDR', header) + art.chunk(b'IDAT', zlib.compress(rows, 1)) + art.chunk(b'IEND', b'')


def bench(home, consumer, case, old, uploads):
    title = consumer is titles
    key = 'Demo' if title else 'org.example.demo'
    root = home / titles.GAMES / key / '.frame-artwork' if title else home / android.APPS_DIR / key
    artwork = root / 'artwork'
    custom = artwork / 'custom'
    custom.mkdir(parents=True)
    hero = custom / 'hero.png'
    if old:
        hero.write_bytes(old)
    sources, siblings = {}, {}
    if case == 'mixed':
        sources['banner'] = png(512, 160, 2)
        siblings = {'grid': png(160, 240, 3), 'logo': png(160, 60, 4)}
        for slot, data in siblings.items():
            (custom / f'{slot}.png').write_bytes(data)
        if title:
            (root.parent / 'icon.png').write_bytes(png(64, 64, 5))

    def transport(command, input=None, timeout=120):
        if command == 'echo $HOME':
            return '.'
        if command == android._update_guard(f'{android.APPS_DIR}/{key}'):
            return ''
        if command == f'cat > {titles.GAMES}/{key}-framecontrol.json':
            return ''
        if command != 'python3 -' or 'custom_artwork' not in input or sizes:
            raise AssertionError(command)
        request = input.encode()
        child = subprocess.run([sys.executable, '-B', '-'], cwd=home, input=request,
                               capture_output=True, timeout=timeout, check=True)
        sizes.update(request_bytes=len(request), reply_bytes=len(child.stdout))
        return child.stdout.decode()

    for phase, upload in zip(('first', 'repeat'), uploads):
        paths = {}
        for slot, data in sources.items():
            path = artwork / f'source-{slot}.png'
            path.write_bytes(data)
            paths[slot] = str(path)
        (artwork / 'input.json').write_text(json.dumps({'images': paths}), encoding='utf-8')
        sizes = {}
        with (patch.object(android, 'ssh', transport),
              patch.object(android, '_meta_or_fail', return_value={'label': key, 'shortcut': 7}),
              patch.object(android, '_shortcut_ids', return_value={7}),
              patch.object(android, '_write_meta'),
              patch.object(titles, '_load_meta', return_value=(key, {'name': key})),
              patch.object(titles, '_library_shortcut', return_value=7),
              patch('frame_steamgriddb.lookup', side_effect=AssertionError('unexpected provider')),
              patch.object(android, 'apply_library', return_value={}) as apply,
              patch.object(android, 'inspect_artwork_dir', return_value={})):
            status = consumer.set_custom_artwork(key, 'hero', upload)

        apply.assert_called_once()
        images = apply.call_args.args[3]
        if title and siblings:
            sources['icon'] = (root.parent / 'icon.png').read_bytes()
        expected = dict(sources, hero=upload)
        if siblings:
            expected = dict(sources, grid=siblings['grid'], hero=upload, logo=siblings['logo'])
        assert sizes and not status['warnings']
        assert list(images.items()) == [(k, ('png', v)) for k, v in expected.items()]
        hashes = [(k, hashlib.sha256(data).hexdigest()) for k, (_, data) in images.items()]
        print(json.dumps(dict(consumer=consumer.__name__, case=case, phase=phase, **sizes,
                              old_bytes=len(old), upload_bytes=len(upload), ordered_hashes=hashes,
                              prepared_bytes=sum(len(data) for _, data in images.values()))))
        old = images['hero'][1]
        hero.write_bytes(old)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkout', type=Path)
    args = parser.parse_args()
    if not (args.checkout / 'tests/sandbox.py').is_file() or not (args.checkout / 'ui/frame_titles.py').is_file():
        parser.error('checkout must be a Frame Control source directory')
    sys.path[:0] = [str(args.checkout.resolve() / folder) for folder in ('tests', 'ui')]
    import sandbox  # isolate home and application data before importing UI modules
    import frame_android as android
    import frame_artwork as art
    import frame_titles as titles

    large = png(1920, 1080, 1)
    uploads = (png(64, 64, 20), png(64, 64, 21))
    for consumer in (android, titles):
        for case, old in [('missing', b''), ('small', png(64, 64, 1)), ('large', large), ('mixed', large)]:
            with tempfile.TemporaryDirectory() as folder:
                bench(Path(folder).resolve(), consumer, case, old, uploads)
