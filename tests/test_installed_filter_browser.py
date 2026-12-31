"""Installed search in a real DOM, with synthetic apps and a deferred refresh."""
import sandbox  # noqa: F401
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Needs Linux Chrome or Chromium')
class InstalledFilterBrowser(unittest.TestCase):
    def test_narrow_restore_and_refresh(self):
        ui = Path(__file__).resolve().parents[1] / 'ui'
        html = (ui / 'index.html').read_text(encoding='utf-8')
        library = html[html.index('<div class="lib" id="androidLibrary">'):html.index('<section class="panel" id="sideloaded">')]
        script = (ui / 'store-ui.js').read_text(encoding='utf-8').replace('</script', r'<\/script')
        page = '''<!doctype html><meta charset="utf-8">
        <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'">
        <pre id="result">pending</pre><div hidden id="importedShortcutsList"></div>
        <dialog id="installedDetail"><div id="installedDetailBody"></div></dialog>
        ''' + library + '<script>' + script + '''</script><script>
        async function exercise() {
          const $ = id => document.getElementById(id);
          const q = $('libQ'), grid = $('andApps'), shortcuts = $('importedShortcutsList');
          const dirty = {}, shared = {devGen: 1};
          let resolve, reject;
          const app = FrameStoreUI.mount({document, shared, hooks: {getTabDirty: () => dirty},
            api: () => new Promise((ok, fail) => { resolve = ok; reject = fail; })});
          function check(ok, why) { if (!ok) throw Error(why); }
          function edit(text, ids) {
            q.focus();
            q.value = text;
            q.dispatchEvent(new Event('input', {bubbles:true}));
            check(document.activeElement === q && q.value === text, 'focus or draft lost');
            const cards = [...grid.querySelectorAll('.lib-card')];
            check(cards.every(c => !c.hidden) && cards.map(c => c.dataset.pkg || c.dataset.impCard).join() === ids,
              'wrong order or hidden cards at ' + text);
          }
          const player = {label:'Vidéo 🎞', package:'player', running:true, vr:true, store_art:{icon:'/source-image/sample'}};
          const item = {name:'Vidéo', id:'one', category:'shortcut', steam_account:'10', status:'ready', launch_supported:true};
          const load = app.loadAndroid();
          resolve({apps:[player, {label:'Voice', package:'mic'}],
                   imported:[item, {...item, id:'two', steam_account:'20', status:'wrong_account'}]});
          await load;
          const card = grid.firstElementChild, icon = card.querySelector('img'), shortcut = shortcuts.lastElementChild;
          edit(' V ', 'player,mic,one,two');
          edit('VIDÉ', 'player,one,two');
          check(icon && grid.firstElementChild === card && card.querySelector('img') === icon, 'matching icon rebuilt');
          check(shortcuts.lastElementChild === shortcut, 'unrelated shortcuts rebuilt');
          check(grid.textContent.includes('Account #10') && grid.textContent.includes('Account #20'), 'lost account labels');
          check(grid.querySelectorAll('[data-imp="launch"]').length === 1, 'wrong account can launch');
          grid.querySelector('[data-imp-details="one"]').click();
          check(app.installedImportedId === 'one' && $('installedDetail').open, 'details click lost');
          $('installedDetail').close();
          app.importedPending.set('one', {});
          edit('vidéo', 'player,one,two');
          check(grid.querySelector('[data-imp="launch"]').disabled &&
            shortcuts.querySelector('[data-imp="launch"]').disabled, 'stale imported action');
          app.importedPending.clear();
          edit('vidéo ', 'player,one,two');
          check(!grid.querySelector('[data-imp="launch"]').disabled, 'stuck imported action');
          edit('vidéo 🎞', 'player');
          edit('vidéo 🎞z', '');
          check(grid.children.length === 1 && grid.firstElementChild.matches('.lib-empty'), 'retained result cards');
          edit('vidéo', 'player,one,two');
          edit('', 'player,mic,one,two');
          grid.firstElementChild.dataset.pkg = 'unexpected';
          edit('v', 'player,mic,one,two');
          $('libFilters').querySelector('[data-lib="vr"]').click();
          edit('v', 'player');
          check($('libFilterLabel').textContent === 'VR', 'filter changed');
          app.androidPending.add('player');
          edit('vi', 'player');
          check(grid.querySelector('[data-and]').disabled, 'lost pending state');
          app.androidPending.clear();
          edit('vid', 'player');
          check(!grid.querySelector('[data-and]').disabled, 'stuck pending');
          const refresh = app.loadAndroid();
          edit('vidé', 'player');
          check(grid.getAttribute('aria-busy') === 'true', 'refresh interrupted');
          reject(Error('offline'));
          await refresh;
          edit('vidéo', 'player');
          check(dirty.android && !$('androidLoadError').hidden, 'offline error lost');
          const retry = app.loadAndroid();
          resolve({apps:[{...player, running:false}], imported:[{...item, steam_account:'30', vr:true}]});
          await retry;
          edit('vidéo ', 'player,one');
          check(!dirty.android && !grid.querySelector('.running') && !grid.textContent.includes('Account #10'), 'stale cards');
          const late = app.loadAndroid();
          shared.devGen++;
          app.clearOnSwitch();
          resolve({apps:[player]});
          await late;
          edit('vidéo 🎞', '');
          check(shortcuts.hidden && grid.querySelector('[data-import-existing]'), 'old headset survived');
        }
        exercise().then(() => document.getElementById('result').textContent = 'pass',
                        e => document.getElementById('result').textContent = e.message);
        </script>'''
        with tempfile.TemporaryDirectory() as folder:
            document = Path(folder) / 'filter.html'
            document.write_text(page, encoding='utf-8')
            run = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                               '--user-data-dir=' + str(Path(folder) / 'profile'), '--dump-dom', document.as_uri()])
        self.assertEqual(run.returncode, 0, run.stderr[-1000:])
        result = re.search(r'<pre id="result">([^<]*)</pre>', run.stdout)
        self.assertIsNotNone(result, run.stderr[-1000:])
        self.assertEqual(result.group(1), 'pass')
