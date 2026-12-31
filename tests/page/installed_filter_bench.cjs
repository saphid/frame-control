// node tests/page/installed_filter_bench.cjs ROOT [video|map]
// Run in a fresh offline Chrome process. Times include synchronous layout, not paint.
const fs = require('node:fs');
const path = require('node:path');
const {tmpdir} = require('node:os');
const {pathToFileURL} = require('node:url');
const {spawnSync} = require('node:child_process');

function measure(workload) {
  const app = FrameStoreUI.mount({document});
  const input = document.getElementById('libQ');
  const grid = document.getElementById('andApps');
  const shortcuts = document.getElementById('importedShortcutsList');
  const video = workload === 'video';
  const queries = video ? ['v','vi','vid','vide','video','video p','video px','v','']
    : ['m','ma','map','map 0','map 00','map 0000','map 0000z','map 0000zz','map 0000','map 00','map ','map','ma','m',''];
  const names = ['Video ', 'Videos ', 'Videochat ', 'Video Player ', 'Vide ', 'Vids ', 'Virtual ', 'Viewer ', 'Voice ', 'Puzzle '];
  const label = i => (video ? names[i % 10] : i % 10 ? 'Tool ' : 'Map ') + String(i).padStart(4, '0');
  function clock(fn) {
    const start = performance.now();
    fn();
    void document.body.offsetHeight;
    return performance.now() - start;
  }
  const sizes = [[40,10], [200,100], [500,500]];
  if (!video) sizes.push([1000,0]);
  return sizes.map(([n, m]) => {
    app.androidApps = Array.from({length:n}, (_,i) => ({
      package:'org.example.p'+i, label:label(i), vr:i%4===0, running:i%37===0,
    }));
    app.importedApps = Array.from({length:m}, (_,i) => ({
      id:'ext'+i, name:label(i)+' External', category:'shortcut', steam_account:'11111',
      source_label:'Steam shortcut', status:'ready', launch_supported:true,
    }));
    const bytes = JSON.stringify([app.androidApps, app.importedApps]).length;
    grid.replaceChildren();
    shortcuts.replaceChildren();
    input.value = app.libState.q = '';
    input.focus();
    void document.body.offsetHeight;
    const first = clock(() => app.renderLibrary());
    if (grid.children.length !== n+m) throw Error('initial count');
    const rows = queries.map(query => {
      const ms = clock(() => {
        input.value = query;
        input.dispatchEvent(new Event('input', {bubbles:true}));
      });
      const ids = [...grid.querySelectorAll('.lib-card')].map(e => e.dataset.pkg || e.dataset.impCard);
      const matches = s => s.toLowerCase().includes(query.trim());
      const expected = [
        ...app.androidApps.filter(a => matches(a.label+' '+a.package)).map(a => a.package),
        ...app.importedApps.filter(a => matches(a.name+' '+a.source_label)).map(a => a.id),
      ];
      if (ids.join() !== expected.join() || !!grid.querySelector('.lib-empty') !== !ids.length ||
          grid.querySelector('.lib-card[hidden]') || shortcuts.querySelectorAll('[data-imp-shortcut]').length !== m ||
          document.activeElement !== input) throw Error('filter mismatch at '+query);
      return {query, ms, count:ids.length, nodes:grid.querySelectorAll('*').length};
    });
    const sum = edits => edits.reduce((total, row) => total + row.ms, 0);
    return {n, m, bytes, first, typing:sum(rows.slice(0, video ? 5 : 3)), total:sum(rows), rows};
  });
}

function fixture(root) {
  const read = file => fs.readFileSync(path.resolve(root, 'ui', file), 'utf8');
  const html = read('index.html');
  const panel = html.slice(html.indexOf('<div class="lib" id="androidLibrary">'), html.indexOf('<section class="panel" id="sideloaded">'));
  return `<!doctype html><meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">
    <style>${read('app.css')}</style><main>${panel}<div hidden><div id="importedShortcutsList"></div></div></main>
    <script>${read('store-ui.js').replace(/<\/script/gi, '<\\/script')}</script>`;
}

module.exports = {fixture, measure};
if (require.main === module) {
  const [, , root = '.', workload = 'video'] = process.argv;
  if (!['video', 'map'].includes(workload)) throw Error('Expected video or map');
  const temp = fs.mkdtempSync(path.join(tmpdir(), 'installed-filter-'));
  try {
    const page = path.join(temp, 'index.html');
    fs.writeFileSync(page, fixture(root) + `<script>
      try { document.body.textContent = JSON.stringify((${measure})('${workload}')); }
      catch (e) { document.body.textContent = e.stack; }
    </script>`);
    const run = spawnSync('google-chrome', ['--headless', '--disable-gpu', '--disable-background-networking',
      '--no-first-run', '--window-size=1200,800', '--user-data-dir='+path.join(temp, 'profile'),
      '--dump-dom', pathToFileURL(page).href], {encoding:'utf8', timeout:90000});
    const body = run.stdout?.split('<body>')[1]?.split('</body>')[0];
    if (run.status !== 0 || !body?.startsWith('[')) throw run.error || Error((body || run.stderr).slice(-1000));
    console.log(JSON.stringify({workload, results:JSON.parse(body)}));
  } finally {
    fs.rmSync(temp, {recursive:true, force:true, maxRetries:5});
  }
}
