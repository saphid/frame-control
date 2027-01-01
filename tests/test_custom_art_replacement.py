"""Exercise both upload actions with their generated readers and real image preparation."""
import sandbox  # noqa: F401  (first, before UI imports)
import base64
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import frame_android as android  # noqa: E402
import frame_artwork as art  # noqa: E402
import frame_titles as titles  # noqa: E402

PNG = (ROOT / 'tests/fixtures/library/icon.png').read_bytes()
OLD = (ROOT / 'tests/fixtures/library/icon.jpg').read_bytes()


def tagged_png(tag):
    return PNG[:-12] + art.chunk(b'tEXt', b'Comment\0' + tag) + PNG[-12:]


class CustomArtReplacementTests(unittest.TestCase):
    def test_upload_keeps_slot_order_without_encoding_or_returning_the_old_image(self):
        for consumer in (android, titles):
            for case, slots in (
                ('present', ['grid', 'hero', 'logo']),
                ('missing', ['grid', 'logo', 'hero']),
                ('empty', ['grid', 'logo', 'hero']),
                ('read_error', ['grid', 'hero']),
                ('fallback', ['grid', 'hero', 'logo']),
            ):
                with self.subTest(consumer=consumer.__name__, case=case), tempfile.TemporaryDirectory() as home:
                    self.check_upload(Path(home).resolve(), consumer, case, slots)

    def check_upload(self, home, consumer, case, slots):
        is_title = consumer is titles
        key = 'Demo' if is_title else 'org.test.demo'
        directory = home / titles.GAMES / key if is_title else home / key
        app = directory / '.frame-artwork' if is_title else directory
        custom = app / 'artwork/custom'
        custom.mkdir(parents=True)
        overrides = dict(grid=tagged_png(b'grid'), hero=tagged_png(b'new'), logo=tagged_png(b'logo'))
        sources = dict(banner=PNG, hero=tagged_png(b'automatic hero'))
        warnings = []
        if case == 'fallback':
            overrides['grid'] = b'bad grid'
            sources.update(wide=b'bad wide', icon=b'bad icon')
            warnings = ['Custom grid unavailable; using fallback art',
                        'Source wide unavailable; using fallback art',
                        'Source icon unavailable; using fallback art']
        for slot in ('grid', 'logo'):
            (custom / f'{slot}.png').write_bytes(overrides[slot])
        target = custom / 'hero.jpg'
        if case != 'missing':
            target.write_bytes(b'' if case == 'empty' else OLD)
        paths = {}
        for slot, data in sources.items():
            path = app / f'artwork/source-{slot}.png'
            path.write_bytes(data)
            paths[slot] = str(path)
        (app / 'artwork/input.json').write_text(json.dumps({'images': paths}), encoding='utf-8')
        icon = tagged_png(b'root icon') if is_title else b''
        if is_title:
            (directory / ('logo.png' if case == 'fallback' else 'icon.png')).write_bytes(icon)

        reads, replies, encoded = [], [], []

        class PriorImage(io.BytesIO):
            def read(self, size=-1):
                reads.append(size)
                if case == 'read_error':
                    raise OSError('unreadable hero')
                return super().read(size)

        def reader_open(path, *args, **kwargs):
            path = Path(path).resolve()
            self.assertTrue(path.is_relative_to(home))
            if path == target:
                return PriorImage(path.read_bytes())
            return open(path, *args, **kwargs)

        def fake_ssh(cmd, input=None, timeout=120):
            if cmd == 'echo $HOME':
                return home.as_posix()
            if not is_title and cmd == android._update_guard(app.as_posix()):
                return ''
            if is_title and cmd == f'cat > {titles.GAMES}/{key}-framecontrol.json':
                self.assertEqual(json.loads(input)['custom_artwork'], sorted(slots))
                return ''
            self.assertEqual(cmd, 'python3 -')
            apk = SimpleNamespace(apk_info=lambda path: {})
            with patch.object(base64, 'b64encode', wraps=base64.b64encode) as encode:
                exec(input, {'sys': SimpleNamespace(modules={'frame_apk': apk}),
                             'open': reader_open, 'print': replies.append})
                encoded.extend(call.args[0] for call in encode.call_args_list)
            return replies[0]

        with (patch.object(android, 'ssh', fake_ssh),
              patch.object(android, 'APPS_DIR', home.as_posix()),
              patch.object(android, '_apk_parser_script', return_value='import base64\n'),
              patch.object(android, '_meta_or_fail', return_value={'label': 'Demo', 'shortcut': 7}),
              patch.object(android, '_shortcut_ids', return_value={7}),
              patch.object(android, '_write_meta'),
              patch.object(titles, '_load_meta', return_value=(key, {'name': 'Demo'})),
              patch.object(titles, '_library_shortcut', return_value=7),
              patch('frame_steamgriddb.lookup', side_effect=AssertionError('unexpected provider')),
              patch.object(art, 'prepare', wraps=art.prepare) as prepare,
              patch.object(android, 'apply_library', return_value={}) as apply,
              patch.object(android, 'inspect_artwork_dir', return_value={})):
            result = consumer.set_custom_artwork(key, 'hero', overrides['hero'])

        self.assertEqual(reads, [] if case == 'missing' else [art.MAX_IMAGE + 1])
        prepare.assert_called_once()
        self.assertEqual(prepare.call_args.args[1], icon)
        self.assertEqual(list(prepare.call_args.args[2].items()), list(sources.items()))
        self.assertEqual(list(prepare.call_args.kwargs['custom'].items()), [(k, overrides[k]) for k in slots])
        self.assertFalse(prepare.call_args.kwargs['use_provider'])
        self.assertEqual(result['warnings'], warnings)
        expected = [('banner', ('png', PNG))]
        if is_title:
            expected.append(('icon', ('png', icon)))
        expected.extend((k, ('png', overrides[k])) for k in slots if case != 'fallback' or k != 'grid')
        apply.assert_called_once()
        self.assertEqual(list(apply.call_args.args[3].items()), expected)
        self.assertEqual(apply.call_args.kwargs['custom_slots'], set(slots))
        self.assertEqual(len(replies), 1)
        self.assertNotIn(base64.b64encode(OLD).decode(), replies[0])
        self.assertNotIn(OLD, encoded)


if __name__ == '__main__':
    unittest.main()
