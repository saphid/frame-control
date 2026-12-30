// The page holds its requests until it knows which headset it's on (frameStart in ui/index.html). Run by test_page_start.py.
const { test } = require('node:test'), assert = require('node:assert/strict'), fs = require('node:fs'), path = require('node:path'), vm = require('node:vm');
const ui = path.join(__dirname, '../ui'), html = fs.readFileSync(path.join(ui, 'index.html'), 'utf8');
const ConnectionUI = require(path.join(ui, 'connection-ui.js')), InputPad = require(path.join(ui, 'input-pad.js')), StoreUI = require(path.join(ui, 'store-ui.js'));
const cut = (from, to) => { const i = html.indexOf(from), j = html.indexOf(to, i); assert.ok(i >= 0 && j > i, from); return html.slice(i, j); };
const tick = () => new Promise(done => setImmediate(done));

/** The shipped request code and start-up lines, with a stand-in for the network. `answer`: what /api/connection says. */
function page({ marked = true, answer = () => new Promise(() => {}) } = {}) {
  const sent = [], timers = [], keys = {}, c = { UI_KEY: 'k', window: { addEventListener: (type, fn, capture) => { keys[type] = [fn, capture]; } }, setOnline() {}, console };
  const after = {};  // the page's first listener for keys that reach the document
  c.globalThis = c;
  if (marked !== null) c.document = { addEventListener: (type, fn) => { after[type] = fn; }, body: { inert: false, hasAttribute: () => marked, removeAttribute(name) { this[name] = 'removed'; } } };
  c.setTimeout = (fn, ms) => timers.push({ fn, ms });
  c.clearTimeout = id => { if (timers[id - 1]) timers[id - 1].cleared = true; };
  c.fetch = async (url, o) => {
    if (url === '/api/connection') return { ok: true, json: async () => answer() };
    sent.push([o.method || 'GET', url, o.headers['X-Frame-Device'] || '']);
    return { ok: true, json: async () => ({ url, devices: [], networks: [] }) };
  };
  vm.createContext(c);
  if (marked !== null) { vm.runInContext(cut('window.frameStart = ', '</script>'), c); c.frameStart = c.window.frameStart; }  // in a page, window is the global object
  vm.runInContext(cut('let devGen = 0;', '// What a panel shows'), c);
  const els = {}, hooks = { startPage: () => c.frameStart.go() }, shared = { get devGen() { return vm.runInContext('devGen', c); }, set devGen(v) { vm.runInContext(`devGen = ${v}`, c); } };
  c.connUI = ConnectionUI.mount({ $: id => els[id] ?? null, window: c.window, api: (...a) => c.api(...a), shared, hooks, bind: false, startPolling: false, log() {}, toast() {} });
  return { c, els, hooks, sent, timers, keys, after, on: id => c.connUI.onConnection(state(id)),
    begin: () => vm.runInContext(cut('if (frameStart.waiting) {\n  frameStart.asking', 'api("/api/host")'), c) };
}
const state = id => ({ now: 1, phase: 'connecting', device: id && { id, name: 'Frame ' + id }, route_generation: 1, devices_rev: 0 });

test('requests wait for the headset, then go to it once and in order', async () => {
  const p = page(), got = [];
  p.c.api('/api/status').then(r => got.push(r.url));
  p.c.api('/api/travel', { action: 'off' });
  p.c.api('/api/host');
  await tick();
  assert.deepEqual(p.sent, [['GET', '/api/host', '']], 'only what is about this computer goes out');
  p.on('B');  // another window switched before this page heard anything
  await tick();
  assert.deepEqual(p.sent.slice(1).filter(x => x[1] !== '/api/devices'), [['GET', '/api/status', 'B'], ['POST', '/api/travel', 'B']]);
  assert.deepEqual(got, ['/api/status']);
  assert.equal(p.c.document.body.inert, false);
  assert.equal(p.c.document.body['data-starting'], 'removed');
  p.c.api('/api/power');
  assert.equal(p.sent.at(-1)[1], '/api/power', 'later requests go at once');
});

test('your privacy choices and contact email are asked for at once, and a switch takes no answer away', async () => {
  const p = page(), got = [];
  p.on('alias-frame');
  for (const [url, body] of [['/api/telemetry'], ['/api/contact'], ['/api/telemetry', { usage: false }], ['/api/contact', { email: '' }], ['/api/status']])
    p.c.api(url, body).then(r => got.push(r.url), e => got.push(e.message));
  p.on('B');  // the same headset once it's saved, say
  await tick();
  assert.deepEqual(got, ['/api/telemetry', '/api/contact', '/api/telemetry', '/api/contact', 'Switched headsets']);
  const early = page();
  early.c.api('/api/telemetry');
  await tick();
  assert.deepEqual(early.sent.map(x => x[1]), ['/api/telemetry']);
});

test('one-time notices wait until the page can be used', async () => {
  for (const marked of [true, false]) {
    const p = page({ marked }), seen = [];
    p.c.loadTelemetry = async () => { seen.push('asked'); };
    vm.runInContext(cut('const telemetryLoaded = ', '\n') + '\ntelemetryLoaded.then(() => seen("loaded"))', Object.assign(p.c, { seen: x => seen.push(x) }));
    await tick();
    assert.deepEqual(seen, marked ? [] : ['asked', 'loaded']);
    if (marked) p.on('A');
    await tick();
    assert.deepEqual(seen, ['asked', 'loaded']);
  }
});

test('an answer that names no headset starts nothing', async () => {
  const p = page();
  p.c.api('/api/status');
  p.on(null);
  await tick();
  assert.deepEqual(p.sent.filter(x => x[1] === '/api/status'), []);
  assert.equal(p.c.document.body.inert, true);
  p.on('A');
  await tick();
  assert.deepEqual(p.sent.filter(x => x[1] === '/api/status'), [['GET', '/api/status', 'A']]);
});

test('the page asks which headset it is on, and starts with the answer', async () => {
  const p = page({ answer: () => state('A') });
  p.c.api('/api/status');
  p.begin();
  await tick(); await tick();
  assert.equal(p.c.document.body.inert, false);
  assert.deepEqual(p.sent.filter(x => x[1] === '/api/status'), [['GET', '/api/status', 'A']]);
});

test('no answer: it goes on at once, and a slow one: after 3 seconds, sending nothing twice', async () => {
  const refused = page({ answer: () => { throw new Error('no server'); } });
  refused.c.fetch = async url => { if (url === '/api/connection') throw new Error('no server'); refused.sent.push(url); return { ok: true, json: async () => ({ devices: [] }) }; };
  refused.c.api('/api/status');
  refused.begin();
  await tick(); await tick();
  assert.deepEqual(refused.sent, ['/api/status']);

  const slow = page();
  slow.c.api('/api/travel', { action: 'on' });
  slow.begin();
  await tick();
  assert.deepEqual(slow.sent, []);
  const last = slow.timers.at(-1);
  assert.equal(last.ms, 3000);
  assert.equal(slow.timers.filter(t => !t.cleared).length, 1, 'counted again from the question, not twice');
  last.fn();
  await tick(); await tick();
  assert.deepEqual(slow.sent, [['POST', '/api/travel', '']], 'as on a page that was never marked');
  slow.on('A');
  await tick();
  assert.equal(slow.sent.filter(x => x[1] === '/api/travel').length, 1);
});

test('a headset named only after the page went on without: every list is dropped, what is being read is asked again, dialogs and typed text stay', async () => {
  for (const [title, wait] of [['in time', false], ['after 3 seconds', true]]) {
    const p = page(), seen = [], report = { open: true, close() { this.open = false; } }, list = { innerHTML: "another headset's" };
    p.els.repDlg = report; p.els.andApps = list;
    for (const name of ['forgetHeadsetTools', 'readHeadsetTool', 'padReset', 'ctrlReset', 'clearStoreOnSwitch', 'dropStoreLists', 'resetShots']) p.hooks[name] = () => seen.push(name);
    p.begin();
    if (wait) p.timers.at(-1).fn();
    const outcome = (...a) => p.c.api(...a).then(() => 'shown', e => e.stale ? 'dropped' : e.message);
    const read = outcome('/api/running'), change = outcome('/api/travel', { action: 'on' });
    p.on('B');
    assert.deepEqual([await read, await change], ['shown', 'shown'], title);
    assert.deepEqual(p.sent.filter(x => x[1] === '/api/running').map(x => x[2]), wait ? ['', 'B'] : ['B'], title);
    assert.equal(p.sent.filter(x => x[1] === '/api/travel').length, 1, 'a change is never sent twice');
    assert.equal(list.innerHTML.includes('Waiting for Frame B'), wait, title);
    p.on('B');
    p.c.connUI.onConnection({ ...state('B'), phase: 'connected' });
    assert.deepEqual(seen, wait ? ['dropStoreLists', 'padReset', 'ctrlReset', 'resetShots', 'forgetHeadsetTools', 'readHeadsetTool'] : [], title + ': once, and nothing typed');
    assert.equal(report.open, true);
    p.on('A');
    assert.equal(report.open, false, 'a switch closes it, as before');
    assert.deepEqual(['padReset', 'ctrlReset', 'clearStoreOnSwitch'].map(name => seen.includes(name)), [true, true, true]);
  }
});

test('after a late name nothing is started twice, and nothing is asked of a headset switched to later', async () => {
  for (const [path, then, asked, end] of [['/api/input?start=1', [], [''], 'shown'], ['/api/macview?restart=1', [], [''], 'shown'],
    ['/api/running', ['C'], [''], 'dropped'], ['/api/input?start=1', ['C'], [''], 'dropped']]) {
    const p = page();
    p.begin();
    p.timers.at(-1).fn();
    const read = p.c.api(path).then(() => 'shown', e => e.stale ? 'dropped' : e.message);
    for (const id of ['B', ...then]) p.on(id);
    assert.equal(await read, end, path + then);
    assert.deepEqual(p.sent.filter(x => x[1] === path).map(x => x[2]), asked, path + then);
  }
});

test('a late name drops your games but not a search of the Steam store', async () => {
  const els = {}, $ = id => els[id] ??= { innerHTML: '', value: '', style: {}, classList: { toggle() {}, add() {}, remove() {} }, setAttribute() {}, querySelectorAll: () => [],
    insertAdjacentHTML(_, more) { this.innerHTML += more; } };
  let found;
  const game = (id, name) => ({ id, name, sort: name, frame: 3, categories: [], minutes: 0 });
  const store = StoreUI.mount({ $, window: {}, document: null, bind: false, shared: { devGen: 0 }, api: path => path === '/api/steam/owned'
    ? Promise.resolve({ country: 'AU', games: [...Array(60)].map((_, i) => game(i, `mine ${i}`)) }) : new Promise(done => { found = done; }) });
  store.setGameSource('owned');
  await store.loadOwned();
  assert.match($('gmGrid').innerHTML, /mine 1</);
  store.dropLists();
  $('gmGrid').innerHTML = '';
  store.moreGames();
  assert.equal($('gmGrid').innerHTML, '', 'Show more adds none of them');
  store.setGameSource('store');
  const search = store.searchStore(0, 'portal');
  await tick(); await tick();
  store.dropLists();
  found({ results: [game(900, 'found it')] });
  await search;
  assert.match($('gmGrid').innerHTML, /found it/);
});

test('the page gives the connection code everything it uses', () => {
  const given = cut('connUI = FrameConnectionUI.mount(', 'captureUI = FrameCaptureUI.mount('), code = fs.readFileSync(path.join(ui, 'connection-ui.js'), 'utf8');
  for (const [, name] of code.matchAll(/hooks\.(\w+)/g)) assert.match(given, new RegExp(`\\b${name}\\b`));
});

test('a page that is not marked never waits: phones, and the headset itself', () => {
  for (const marked of [false, null]) {
    const p = page({ marked });
    p.c.api('/api/status');
    assert.deepEqual(p.sent, [['GET', '/api/status', '']]);  // sent before anything else can run
    if (marked !== null) p.begin();
    assert.deepEqual(p.timers, []);
    assert.deepEqual(p.keys, {});
  }
});

test('the keyboard starts by itself next time only once a start was accepted', async () => {
  for (const [reply, saved] of [[async () => ({ state: 'starting' }), ['padUsed=1']], [async () => { throw new Error('switched'); }, []]]) {
    const kept = [];
    const pad = InputPad.mount({ $: () => ({ classList: { toggle() {} } }), api: reply, shared: { devGen: 0 }, bind: false, setTimeout: () => 1, clearTimeout() {},
      clientPreferences: { get: () => null, set: (k, v) => kept.push(`${k}=${v}`) } });
    await pad.padStart();
    assert.deepEqual(kept, saved);
  }
});

test('a first answer that breaks off is ignored: the page goes on at once, as without one', async () => {
  for (const answer of [() => { throw new SyntaxError('broken off'); }, () => ({}), () => ({ ...state('A'), device: {} })]) {
    const p = page({ answer });
    p.c.api('/api/status');
    p.begin();
    await tick(); await tick();
    assert.equal(p.c.document.body.inert, false);
    assert.equal(p.c.connUI.link.s, null);
    assert.deepEqual(p.sent.filter(x => x[1] === '/api/status'), [['GET', '/api/status', '']]);
    p.on('B');
    assert.equal(p.c.window.connDevice, 'B', 'the events still name it');
  }
});

test('an answer that arrives after newer news changes nothing', async () => {
  let answer;
  const p = page({ answer: () => new Promise(done => { answer = done; }) });
  p.begin();
  await tick();
  p.on('A');
  p.on('B');
  answer(state('A'));
  await tick(); await tick();
  assert.equal(p.c.window.connDevice, 'B');
  assert.equal(p.c.connUI.link.s.device.id, 'B');

  const nameless = page({ answer: () => new Promise(done => { answer = done; }) });
  nameless.begin();
  await tick();
  nameless.on(null);  // news that names no headset isn't newer in any way that matters
  answer(state('A'));
  await tick(); await tick();
  assert.equal(nameless.c.window.connDevice, 'A');
});

for (const initialFirst of [true, false]) test(`startup and connection fallback keep the newer answer (initial first: ${initialFirst})`, async () => {
  let answer;
  const p = page({ answer: () => new Promise(done => { answer = done; }) });
  p.begin();
  await tick();
  const older = { ...state('A'), version: 7, now: 100 };
  const newer = { ...state('B'), version: 8, now: 101 };
  if (!initialFirst) p.c.connUI.onConnection(older);
  answer(newer);
  await tick();
  if (initialFirst) p.c.connUI.onConnection(older);
  await p.c.api('/api/status');
  assert.equal(p.c.window.connDevice, 'B');
  assert.equal(p.sent.at(-1)[2], 'B');
  // Restarting the local server resets the version counter.
  p.c.connUI.onConnection({ ...state('C'), version: 1, now: 102 });
  assert.equal(p.c.window.connDevice, 'C');
});

test('no shortcut works while the page waits, except in a dialog that is already open', () => {
  const p = page(), press = (type, dialog) => {
    let stopped = false;
    const [listen, capture] = p.keys[type];
    assert.equal(capture, true, 'before any other listener');
    listen({ target: { closest: () => dialog }, stopImmediatePropagation() { stopped = true; } });
    return stopped;
  };
  const leaves = type => { let left = true; p.after[type]({ stopImmediatePropagation() { left = false; } }); return left; };
  for (const type of ['keydown', 'keyup']) assert.deepEqual([press(type, null), press(type, {}), leaves(type)], [true, false, false]);
  p.on('A');
  for (const type of ['keydown', 'keyup']) assert.deepEqual([press(type, null), leaves(type)], [false, true]);
});

test('the wait and its limit are set before any other script, so none of them can leave the page locked', async () => {
  assert.ok(html.indexOf('window.frameStart = ') < html.indexOf('<script', html.indexOf('window.frameStart = ')));
  assert.equal(html.slice(html.indexOf('<body>'), html.indexOf('window.frameStart = ')).match(/<script/g).length, 1);
  assert.doesNotMatch(html.slice(0, html.indexOf('<body>')), /<script/);
  const c = { document: { addEventListener() {}, body: { inert: false, hasAttribute: () => true, removeAttribute() {} } }, clearTimeout() {} }, timers = [];
  c.window = { addEventListener() {} };
  c.setTimeout = (fn, ms) => timers.push([fn, ms]);
  vm.createContext(c);
  vm.runInContext(cut('window.frameStart = ', '</script>'), c);
  assert.deepEqual(timers.map(t => t[1]), [3000]);
  assert.equal(c.document.body.inert, true);
  timers[0][0]();
  assert.equal(c.document.body.inert, false);
});

test('an early drop is refused with a word, and leaves nothing on the page', () => {
  const listeners = {}, said = [], sent = [], drop = { classList: { add() {}, remove() {} } }, zone = { hidden: true };
  const c = { window: { addEventListener: (type, fn) => { listeners[type] = fn; } }, document: { querySelector: () => null }, drop,
    $: () => zone, toast: text => said.push(text), sendFiles: files => sent.push(files.length), frameStart: { waiting: true } };
  vm.createContext(c);
  vm.runInContext(cut('let dragDepth = 0;', 'function upload('), c);
  const e = { dataTransfer: { types: ['Files'], items: [], files: ['a.apk'] }, preventDefault() {} };
  listeners.dragenter(e);
  assert.equal(zone.hidden, false);
  listeners.drop(e);
  assert.equal(zone.hidden, true);
  assert.match(said[0], /still starting/);
  assert.deepEqual(sent, []);
  c.frameStart.waiting = false;
  listeners.dragenter(e);
  assert.equal(zone.hidden, false, 'the next drag is counted from the start');
  listeners.drop(e);
  assert.deepEqual([zone.hidden, sent.length, said.length], [true, 1, 1]);
});

function latePage() {
  const p = page();
  p.begin();
  p.timers.at(-1).fn();
  return p;
}

test('late identification removes installed-app actions until the named headset supplies new details', () => {
  const p = latePage();
  p.els.installedDetail = { open: false, showModal() { this.open = true; }, close() { this.open = false; } };
  p.els.installedDetailBody = {};
  const store = StoreUI.mount({ $: id => p.els[id], window: p.c.window, bind: false, shared: { devGen: 0 } });
  p.hooks.dropStoreLists = store.dropLists;
  store.androidApps = [{ package: 'example.app', label: 'A' }];
  store.openInstalledApp('example.app');
  assert.match(p.els.installedDetailBody.innerHTML, /data-and="remove"/);
  p.on('B');
  assert.equal(p.els.installedDetail.open, false);
  assert.equal(store.installedPackage, null);
  assert.equal(p.els.installedDetailBody.innerHTML, '');
  store.openInstalledApp('example.app');
  assert.equal(p.els.installedDetail.open, false);
  store.androidApps = [{ package: 'example.app', label: 'B' }];
  store.openInstalledApp('example.app');
  assert.match(p.els.installedDetailBody.innerHTML, /data-name="B"/);
});

function browseApps(p, runJob) {
  const offer = { source: 'fdroid', id: 'player', package: 'org.player', name: 'Player', downloadable: true };
  const els = p.els;
  els.appDetail = { open: false, showModal() { this.open = true; }, close() { this.open = false; } };
  els.detailBody = {}; els.detailInstall = {};
  let details; const lists = [];
  const store = StoreUI.mount({ $: id => els[id], window: p.c.window, bind: false, shared: { devGen: 0 }, runJob,
    api: (url, body) => {
      if (url.startsWith('/api/sources/details?')) return new Promise(done => { details = done; });
      if (url === '/api/android' && !body) return new Promise(done => lists.push(done));
      return p.c.api(url, body);
    } });
  p.hooks.dropStoreLists = store.dropLists;
  store.androidApps = []; // A completed inventory with no copy of this app.
  store.sourceState.apps = [{ name: 'Player', offers: [offer] }];
  store.gm.storeDraft = 'portal';
  return { store, details: () => details({}), lists, list: () => lists.at(-1)({ apps: [] }) };
}

for (const phase of ['connecting', 'connected']) for (const action of ['View installed app', 'Open in Steam', 'Add game data']) {
  test(`late identification while ${phase} retires ${action} before the Android list arrives`, async () => {
    const p = latePage(), { store, details, list } = browseApps(p);
    if (action === 'View installed app') store.androidApps = [{ package: 'org.player' }];
    else store.sourceState.jobs.set('fdroid:player', { done: true, result: { package: 'org.player', game_data: action === 'Add game data' } });
    const opening = store.openStoreApp(0);
    assert.equal(p.els.detailInstall.textContent, action);
    p.c.connUI.onConnection({ ...state('B'), phase });
    const loading = store.loadAndroid();
    details(); await opening;
    await store.installStoreApp();
    assert.deepEqual(p.sent.filter(([method]) => method === 'POST'), []);
    assert.equal(p.els.appDetail.open, false);
    assert.equal(p.els.detailBody.innerHTML, '');
    for (const job of store.sourceState.jobs.values()) {
      assert.equal(job.checking, true);
      assert.equal(job.result, undefined);
    }
    assert.equal(store.gm.storeDraft, 'portal');
    list(); await loading;
    assert.equal(store.sourceState.jobs.size, 0);
    const fresh = store.openStoreApp(0); details(); await fresh;
    assert.equal(p.els.detailInstall.textContent, 'Install on the Frame');
  });
}

for (const id of ['A', 'B']) test(`late name ${id} keeps one install pending until fresh inventory arrives`, async () => {
  const p = latePage(); let finish, progress, starts = 0;
  const { store, details, lists } = browseApps(p, (label, key, start, report) => {
    starts++; progress = report; return new Promise(done => { finish = done; });
  });
  const open = async () => { const opening = store.openStoreApp(0); details(); await opening; };
  await open(); const job = store.installStoreApp(); progress({ stage: 'Downloading', percent: 31 });
  p.on(id);
  const before = store.loadAndroid(); lists[0]({ apps: [] }); await before;
  await open(); const button = p.els.detailInstall;
  assert.equal(button.textContent, 'Downloading 31%'); assert.equal(button.disabled, true);
  progress({ stage: 'Installing' }); assert.match(button.textContent, /Installing/);
  void store.installStoreApp(); assert.equal(starts, 1);
  finish({ package: 'org.player', game_data: true }); await tick();
  assert.equal(lists.length, 2); assert.equal(button.disabled, true);
  void store.installStoreApp(); assert.equal(starts, 1);
  lists[1]({ apps: id === 'A' ? [{ package: 'org.player' }] : [] }); await job; await tick();
  assert.equal(button.textContent, id === 'A' ? 'View installed app' : 'Install on the Frame');
  assert.equal(button.disabled, false); assert.equal(store.sourceState.jobs.size, 0);
});

for (const github of [false, true]) for (const gameData of [false, true]) {
  test(`install finishes before the first headset name, GitHub ${github}, game data ${gameData}`, async () => {
    const p = latePage(); let starts = 0;
    const { store, details, lists } = browseApps(p, async () => {
      starts++; return { package: 'org.player', game_data: gameData };
    });
    if (github) Object.assign(store.sourceState.apps[0].offers[0],
      { source: 'github', id: 'KhronosGroup/OpenXR-SDK-Source', package: null });
    const open = async () => { const opening = store.openStoreApp(0); details(); await opening; };
    const installed = { apps: [{ package: 'org.player', label: 'On A' }] };
    await open(); await store.installStoreApp(); lists[0](installed); await tick();
    const button = p.els.detailInstall;
    assert.equal(button.textContent, gameData ? 'Add game data' : 'Open in Steam');
    p.on('A');
    const named = store.loadAndroid(); await open();
    assert.equal(button.disabled, true);
    void store.installStoreApp(); assert.equal(starts, 1);
    lists[1]({ error: 'HTTP 200' }); await named; await open();
    assert.equal(button.textContent, 'Check installed apps');
    const retry = store.installStoreApp(); assert.equal(starts, 1);
    lists[2](installed); await retry;
    assert.equal(button.textContent, 'View installed app');
    await store.installStoreApp(); assert.equal(store.installedPackage, 'org.player');
    assert.equal(starts, 1);
    assert.deepEqual(p.sent.filter(([method]) => method === 'POST'), []);
  });
}

test('a missed post-install read retries the inventory, never the download', async () => {
  const p = latePage(); let finish, starts = 0;
  const { store, details, lists } = browseApps(p, () => { starts++; return new Promise(done => { finish = done; }); });
  const opening = store.openStoreApp(0); details(); await opening;
  const job = store.installStoreApp(); p.on('A'); finish({ package: 'org.player' }); await tick();
  const newer = store.loadAndroid(); lists[0]({ apps: [] }); await job;
  lists[1](Promise.reject(new Error('Offline'))); await newer;
  const again = store.openStoreApp(0); details(); await again;
  assert.equal(p.els.detailInstall.textContent, 'Check installed apps');
  const retry = store.installStoreApp(); assert.equal(starts, 1);
  lists[2]({ apps: [{ package: 'org.player' }] }); await retry;
  assert.equal(p.els.detailInstall.textContent, 'View installed app');
});

for (const missingPackage of [false, true]) for (const broken of [false, true]) {
  test(`post-install inventory with unknown package ${missingPackage} and broken reply ${broken}`, async () => {
    const p = latePage(); let finish, starts = 0;
    const { store, details, lists } = browseApps(p, () => { starts++; return new Promise(done => { finish = done; }); });
    const offer = store.sourceState.apps[0].offers[0];
    if (missingPackage) Object.assign(offer, { source: 'github', id: 'KhronosGroup/OpenXR-SDK-Source', package: null });
    const open = async () => { const opening = store.openStoreApp(0); details(); await opening; };
    await open(); const job = store.installStoreApp(); p.on('A');
    const early = store.loadAndroid(); lists[0]({ apps: [] }); await early;
    await open(); finish({ package: 'org.player', game_data: true }); await tick();
    const installed = { apps: [{ package: 'org.player', label: 'On A' }] };
    if (broken) {
      lists[1]({ error: 'HTTP 200' }); await job; await open();
      assert.equal(p.els.detailInstall.textContent, 'Check installed apps');
      for (const reply of [null, { apps: {} }, installed]) {
        const retry = store.installStoreApp(); assert.equal(starts, 1);
        lists.at(-1)(reply); await retry;
      }
    } else { lists[1](installed); await job; }
    assert.equal(p.els.detailInstall.textContent, 'View installed app');
    p.els.appDetail.close(); await open();
    assert.equal(p.els.detailInstall.textContent, 'View installed app');
    void store.installStoreApp(); assert.equal(starts, 1);
    assert.equal(store.installedPackage, 'org.player');
    store.clearOnSwitch(); await open();
    const refresh = store.loadAndroid(); lists.at(-1)({ apps: [] }); await refresh;
    assert.equal(p.els.detailInstall.textContent, 'Install on the Frame');
    assert.equal(store.installedPackage, null);
  });
}

function metaPage(confirm) {
  const p = latePage(), posts = [], prompts = []; let click;
  const box = { addEventListener(type, fn) { click = fn; } };
  const store = StoreUI.mount({ $: id => id === 'metaApps' ? box : null, window: p.c.window,
    confirm: text => { prompts.push(text); confirm?.(p, store); return true; },
    runJob: (label, key, start) => start(), api: async (url, body) => { posts.push([url, body, p.c.window.connDevice]); return { message: 'Ran' }; } });
  p.hooks.dropStoreLists = store.dropLists; p.hooks.clearStoreOnSwitch = store.clearOnSwitch;
  store.metaLib.connected = true; store.metaLib.apps = [{ package: 'org.player', title: 'Player', id: '1' }];
  const populate = () => { store.androidApps = [{ package: 'org.player' }]; store.renderMetaApps(); };
  const testAgain = () => click({ target: { closest: () => ({ dataset: { metaTest: 'org.player' } }) } });
  return { p, posts, prompts, store, box, populate, testAgain };
}

for (const named of [false, true]) test(`Meta tests require fresh inventory after ${named ? 'switching' : 'late identification'}`, async () => {
  const { p, posts, prompts, store, box, populate, testAgain } = metaPage();
  if (named) p.on('A');
  store.metaLib.results.set('org.player', 'Old result'); populate();
  assert.match(box.innerHTML, /data-meta-test/); p.on('B');
  assert.doesNotMatch(box.innerHTML, /data-meta-test|On the Frame|Old result/);
  await testAgain(); assert.equal(prompts.length, 0); assert.deepEqual(posts, []);
  populate(); await testAgain(); assert.match(prompts[0], /Frame B/);
  assert.deepEqual(posts, [['/api/meta', { action: 'test', package: 'org.player' }, 'B']]);
  assert.match(box.innerHTML, /Ran/);
});

test('a switch during Meta confirmation invalidates even a package also installed on B', async () => {
  const { p, populate, testAgain, posts, prompts } = metaPage(p => { p.on('B'); populate(); });
  p.on('A'); populate(); await testAgain();
  assert.equal(prompts.length, 1); assert.deepEqual(posts, []);
});

test('a delayed install cancellation cannot remove the same offer’s job on the newly named headset', async () => {
  const p = latePage(); let finish;
  const { store, details } = browseApps(p, () => new Promise(done => { finish = done; }));
  const opening = store.openStoreApp(0); details(); await opening;
  const prior = store.installStoreApp();
  p.on('B');
  const current = { done: false, stage: 'Installing' };
  store.sourceState.jobs.set('fdroid:player', current);
  finish(null); await prior;
  assert.equal(store.sourceState.jobs.get('fdroid:player'), current);
});

test('late identification forgets the desktop window and picker before capture can target B', () => {
  const p = latePage(), desk = { panels: [{ window: 10 }], pick: '0/10', focus: '0/10', shown: '0/10', loaded: true, request: 4 };
  p.els.panelPick = { innerHTML: 'A', value: desk.pick };
  const pad = InputPad.mount({ $: id => p.els[id], window: p.c.window, hooks: { getDesk: () => desk }, bind: false,
    clearTimeout() {}, cancelAnimationFrame() {} });
  p.hooks.ctrlReset = pad.ctrlReset;
  p.on('B');
  assert.deepEqual(desk.panels, []);
  assert.deepEqual([desk.pick, desk.focus, desk.shown, desk.loaded], ['', null, null, false]);
  assert.ok(desk.request > 4);
  assert.equal(p.els.panelPick.innerHTML, '');
});

test('only safe list POSTs repeat with their original body on late identification', async () => {
  const p = latePage(), requests = [];
  p.c.fetch = async (url, opts) => {
    const device = opts.headers['X-Frame-Device'] || 'A';
    if (opts.body) requests.push([url, JSON.parse(opts.body), device]);
    return { ok: true, json: async () => ({ device, devices: [], networks: [] }) };
  };
  const calls = [['/api/panels', 'list'], ['/api/media', 'list'], ['/api/panels', 'focus'], ['/api/media', 'play'], ['/api/android', 'list']];
  const reads = calls.map(([path, action]) => p.c.api(path, { action }));
  p.on('B');
  assert.deepEqual((await Promise.all(reads)).map(r => r.device), ['B', 'B', 'A', 'A', 'A']);
  assert.deepEqual(requests.slice(5), [['/api/panels', { action: 'list' }, 'B'], ['/api/media', { action: 'list' }, 'B']]);
});

test('already loaded media and panel names are cleared as soon as the headset is identified', () => {
  const p = latePage();
  p.els.mediaFile = { innerHTML: 'private.mp4' };
  p.els.mediaState = { textContent: 'Playing private.mp4' };
  p.els.panelList = { innerHTML: 'A' };
  p.on('B');
  assert.doesNotMatch(p.els.mediaFile.innerHTML + p.els.mediaState.textContent, /private/);
  assert.match(p.els.panelList.innerHTML, /Waiting for Frame B/);
});

const privacyState = { usage: false, compat: false, diagnostics: false, noticeShown: true, sent: [],
  id: 'user', problem: null, blocked: null, queued: 0, undeleted: false };

function privacyPage() {
  const p = page();
  p.on('A');
  Object.assign(p.c, { $: id => p.els[id] ??= {}, flushPendingTabs() {}, setRepHint() {}, checkContactPrompt() {},
    telemetryLoaded: Promise.resolve(), telemetryReady: false, toast() {} });
  vm.runInContext(cut('const telemetry = ', 'const telemetryLoaded = ') +
    cut('const contact = ', '// Settled once the one-off cards'), p.c);
  return p;
}

test('a delayed privacy read cannot undo a saved diagnostics choice after a switch', async () => {
  const p = privacyPage();
  let release;
  const fetch = p.c.fetch;
  p.c.fetch = async (path, opts) => path !== '/api/telemetry' ? fetch(path, opts) : ({ ok: true, json: async () => opts.body ? { ...privacyState, diagnostics: true }
    : new Promise(done => { release = done; }) });
  const loading = p.c.loadTelemetry();
  await tick();
  p.on('B');
  await p.c.setTelemetry({ diagnostics: true });
  assert.equal(p.els.tDiag.checked, true);
  release(privacyState);
  await loading;
  assert.equal(p.els.tDiag.checked, true);
});

test('an initial contact read updates saved status but preserves an edited draft across a switch', async () => {
  const p = privacyPage();
  let release;
  const fetch = p.c.fetch;
  p.c.fetch = async (path, opts) => path !== '/api/contact' ? fetch(path, opts) :
    ({ ok: true, json: () => new Promise(done => { release = done; }) });
  const loading = p.c.loadContact();
  await tick();
  p.c.$('cEmail').value = 'draft@example.org';
  p.c.$('cUpdates').checked = true;
  p.c.$('contactForm').oninput?.();
  p.on('B');
  release({ email: 'saved@example.org', updates: false, followup: false });
  await loading;
  assert.equal(p.els.cEmail.value, 'draft@example.org');
  assert.equal(p.els.cUpdates.checked, true);
  assert.match(p.els.cStatus.textContent, /saved@example.org/);
});

test('a later opt-out commits after an earlier opt-in even across a switch', async () => {
  const p = privacyPage(), writes = [];
  let saved = false, resume;
  const delayed = new Promise(done => { resume = done; });
  p.c.api = async (_, change) => {
    if (!change) return { devices: [], networks: [] };
    writes.push(change.diagnostics);
    if (change.diagnostics) await delayed;
    saved = change.diagnostics;
    return { ...privacyState, diagnostics: saved };
  };
  const enable = p.c.setTelemetry({ diagnostics: true });
  await tick();
  p.on('B');
  const disable = p.c.setTelemetry({ diagnostics: false });
  await tick();
  resume();
  await Promise.all([enable, disable]);
  assert.deepEqual(writes, [true, false]);
  assert.equal(saved, false);
  assert.equal(p.els.tDiag.checked, false);
});

test('a queued privacy change with a lost reply stays unconfirmed across switches until read back', async () => {
  const p = privacyPage(), requests = [], messages = [];
  const { $, document } = p.c;
  const focused = $('tDiag');
  const again = $('tAgain');
  focused.focus = () => { if (!focused.disabled) document.activeElement = focused; };
  again.focus = () => { if (!again.hidden) document.activeElement = again; };
  focused.focus();
  p.c.toast = (message, error) => messages.push({ message, error });
  const fetch = p.c.fetch;
  p.c.fetch = (path, opts) => path !== '/api/telemetry' ? fetch(path, opts)
    : new Promise(resolve => requests.push({ body: opts.body && JSON.parse(opts.body), resolve }));
  const enable = p.c.setTelemetry({ diagnostics: true });
  document.activeElement = document.body;
  p.on('B');
  const disable = p.c.setTelemetry({ diagnostics: false });
  const drained = p.c.window.waitForPrivacySaves();
  assert.equal(requests.length, 1);
  requests[0].resolve(Response.json({ ...privacyState, diagnostics: true }));
  await tick();
  assert.equal(await enable, false);
  assert.ok(focused.disabled && !$('privacyPending').hidden);
  assert.equal(requests.length, 2);
  requests[1].resolve(new Response('{"diagnostics":'));
  assert.equal(await disable, false);
  await drained;
  assert.ok($('privacyPending').hidden && focused.indeterminate && focused.disabled);
  assert.equal(document.activeElement, again);
  assert.ok(messages.length && messages.every(m => m.error));
  p.on('A');
  requests[2].resolve(new Response('{}', { status: 503 }));
  await tick();
  assert.ok(focused.indeterminate && !$('tAgain').hidden);
  const check = $('tAgain').onclick();
  requests[3].resolve(Response.json(privacyState));
  await check;
  assert.ok(!focused.indeterminate && !focused.disabled && !focused.checked);
  assert.deepEqual(requests.map(r => r.body), [{ diagnostics: true }, { diagnostics: false }, undefined, undefined]);
});

const address = email => ({ email, updates: !!email, followup: false });
test('removal commits after pending contact saves, including the prompt', async () => {
  for (const fromPrompt of [false, true]) {
    const p = privacyPage();
    let saved, resume;
    const delayed = new Promise(done => { resume = done; });
    p.c.api = async (_, change) => {
      if (change.email) await delayed;
      saved = change;
      return saved;
    };
    const add = p.c.saveContact({ ...address('new@example.org'), fromPrompt });
    await tick();
    const remove = p.c.saveContact(address(''));
    await tick();
    resume();
    await Promise.all([add, remove]);
    assert.equal(saved.email, '');
    assert.equal(p.els.cEmail.value, '');
    assert.equal(p.els.cRemove.hidden, true);
  }
});

test('a report refreshes clean contact fields and keeps edits made during a save', async () => {
  for (const dirty of [false, true]) {
    const p = privacyPage(), $ = p.c.$;
    Object.assign(p.c, { log() {}, bugDiagnostics: () => '' });
    vm.runInContext(cut('$("bugForm").onsubmit =', 'if (window.frameApp && window.frameApp.onReportProblem)'), p.c);
    $('bugForm').reportValidity = () => true;
    const report = { email: 'report@example.org', updates: false, followup: true };
    p.c.api = async (path, change) => path === '/api/report' ? {id: 1} : change || report;
    $('cEmail').value = 'old@example.org';
    $('cUpdates').checked = true;
    $("cFollowup").checked = false;
    $('contactForm').oninput();
    const save = p.c.saveContact(address('old@example.org'));
    if (dirty) {
      $('cEmail').value = 'draft@example.org';
      $('contactForm').oninput();
    }
    await save;
    $('bugFollowup').checked = true;
    $('bugContact').value = report.email;
    await $('bugForm').onsubmit({preventDefault() {}});
    await tick();
    assert.equal($('cEmail').value, dirty ? 'draft@example.org' : report.email);
    assert.equal($('cUpdates').checked, dirty);
    assert.equal($('cFollowup').checked, !dirty);
    assert.match($('cStatus').textContent, /report@example.org/);
  }
});

test('reload warns until both queued removal and opt-out have settled', async () => {
  const p = privacyPage(), waiting = [];
  p.c.api = (path, body) => new Promise(resolve => waiting.push(() => resolve(path === '/api/telemetry' ? { ...privacyState, ...body } : body)));
  const pending = () => {
    let blocked = false;
    p.keys.beforeunload?.[0]({ preventDefault() { blocked = true; } });
    assert.equal(p.els.privacyPending?.hidden, !blocked);
    return blocked;
  };
  const writes = [p.c.setTelemetry({ diagnostics: true }), p.c.setTelemetry({ diagnostics: false }),
    p.c.saveContact(address('first@example.org')), p.c.saveContact(address(''))];
  await tick();
  assert.equal(waiting.length, 2);
  assert.equal(pending(), true);
  waiting.shift()(); waiting.shift()();
  await tick();
  assert.equal(waiting.length, 2);
  assert.equal(pending(), true);
  waiting.shift()();
  await tick();
  assert.equal(pending(), true);
  waiting.shift()();
  await Promise.all(writes);
  assert.equal(pending(), false);
});

test('a rejected contact edit reconciles saved report contact without replacing the draft', async () => {
  const p = privacyPage(), $ = p.c.$;
  const saved = { email: 'report@example.org', updates: false, followup: true };
  let first;
  p.c.api = async (_, body) => {
    if (body) throw new Error('invalid email');
    if (!first) return new Promise(resolve => { first = resolve; });
    return saved;
  };
  $('cRemove').hidden = true;
  const read = p.c.loadContact();
  await tick();
  $('cEmail').value = 'draft@example';
  $('cUpdates').checked = true;
  $('contactForm').oninput();
  await assert.rejects(p.c.saveContact(address('draft@example')), /invalid email/);
  first(saved);
  await read;
  await tick();
  assert.equal($('cRemove').hidden, false);
  assert.match($('cStatus').textContent, /report@example.org/);
  assert.equal($('cEmail').value, 'draft@example');
  assert.equal($('cUpdates').checked, true);
});

test('late identification closes custom artwork and removes imported Open buttons until refreshed', async () => {
  const p = latePage(), box = p.els.importedShortcutsList = {};
  let open = true;
  p.c.window.frameCustomArtwork = { close() { open = false; } };
  let finish;
  const store = StoreUI.mount({ $: id => p.els[id], window: p.c.window, bind: false, shared: { devGen: 0 },
    act: () => new Promise(resolve => { finish = resolve; }) });
  p.hooks.dropStoreLists = store.dropLists;
  const item = { id: 'shared', category: 'shortcut', status: 'ready', launch_supported: true };
  store.importedApps = [{ ...item, name: 'Old shortcut' }];
  store.renderImportedShortcuts();
  assert.match(box.innerHTML, /data-imp="launch"/);
  const refresh = store.refreshImportedApps();
  p.on('B');
  finish({ items: [{ ...item, name: 'Stale refresh' }] });
  await refresh;
  assert.deepEqual([open, box.hidden, box.innerHTML], [false, true, '']);
  store.importedApps = [{ ...item, name: 'New shortcut' }];
  store.renderImportedShortcuts();
  assert.match(box.innerHTML, /New shortcut/);
  assert.match(box.innerHTML, /data-imp="launch"/);
});

test('desktop restart drains both privacy queues including changes made during the wait', async () => {
  const p = privacyPage(), replies = [], sent = [];
  p.c.api = (path, body) => new Promise(resolve => {
    sent.push(body.email ?? body.diagnostics);
    replies.push(() => resolve(path === '/api/telemetry' ? { ...privacyState, ...body } : body));
  });
  p.c.setTelemetry({ diagnostics: true });
  p.c.saveContact(address('first@example.org'));
  await tick();
  let ready = false;
  const waiting = Promise.resolve(p.c.window.waitForPrivacySaves?.()).then(() => { ready = true; });
  p.c.setTelemetry({ diagnostics: false });
  p.c.saveContact(address(''));
  replies.splice(0).forEach(answer => answer());
  await tick();
  assert.equal(ready, false);
  assert.deepEqual(sent.filter(v => typeof v === 'boolean'), [true, false]);
  assert.deepEqual(sent.filter(v => typeof v === 'string'), ['first@example.org', '']);
  replies.splice(0).forEach(answer => answer());
  await waiting;
  assert.equal(ready, true);
});

for (const installed of [true, false]) test(`Steam details forget ${installed ? 'Play' : 'Install'} while preserving the store search and pending public details`, async () => {
  const p = latePage(), els = p.els;
  els.steamDetail = { open: false, showModal() { this.open = true; } };
  els.steamDetailBody = {}; els.steamDetailActions = {}; els.steamDetailOwnership = {}; els.gmDl = {};
  const game = { id: 7, name: 'Puzzle', frame: 3 };
  let details;
  const store = StoreUI.mount({ $: id => els[id], window: p.c.window, bind: false, shared: { devGen: 0 },
    api: path => path === '/api/steam/owned' ? Promise.resolve({ country: 'AU', games: [{ ...game, installed: !installed }] })
      : new Promise(done => { details = done; }) });
  p.hooks.dropStoreLists = store.dropLists;
  Object.assign(store.gm, { country: 'AU', store: [game], storeDraft: 'puzz', owned: [game], byId: new Map([[7, { ...game, installed }]]) });
  const pending = store.openSteamDetail(7);
  const old = installed ? /data-launch="7"/ : /data-gm="install"/;
  assert.match(els.steamDetailBody.innerHTML, old);
  els.steamDetailActions.innerHTML = store.gameButtons(7, game.name, false, true);
  els.steamDetailOwnership.textContent = installed ? 'Installed on Frame' : 'In your library';
  store.gm.dl = { appid: 8 }; els.gmDl.textContent = 'Downloading';
  p.on('B');
  assert.equal(els.steamDetail.open, true);
  assert.equal(els.steamDetailOwnership.textContent, 'Ownership not checked');
  assert.doesNotMatch(els.steamDetailActions.innerHTML, /data-launch|data-gm|data-mod/);
  assert.equal(els.gmDl.textContent, '');
  details({ game: { description: 'Public details' } }); await pending;
  assert.match(els.steamDetailBody.innerHTML, /Public details/);
  assert.doesNotMatch(els.steamDetailBody.innerHTML, /data-launch|data-gm|data-mod|Installed on Frame|In your library/);
  assert.equal(store.gm.storeDraft, 'puzz');
  await store.loadOwned();
  assert.equal(els.steamDetailOwnership.textContent, installed ? 'In your library' : 'Installed on Frame');
  assert.match(els.steamDetailActions.innerHTML, installed ? /data-gm="install"/ : /data-launch="7"/);
  assert.doesNotMatch(els.steamDetailActions.innerHTML, old);
});

function modPage() {
  const p = latePage(), calls = [], els = p.els;
  for (const id of ['modTitle', 'modState', 'modMsg', 'modInstall', 'modStart', 'modRemove', 'modClose']) els[id] = {};
  els.modDlg = { showModal() { this.open = true; }, close() { this.open = false; } };
  p.c.$ = id => els[id]; p.c.act = (_, fn) => fn();
  p.c.document.body.addEventListener = (_, fn) => { p.open = mod => fn({ target: { closest: () => ({ dataset: { mod, name: 'Puzzle' } }) } }); };
  const fetch = p.c.fetch;
  p.c.fetch = async (url, opts) => {
    if (url !== '/api/mods') return fetch(url, opts);
    const { action, appid } = JSON.parse(opts.body);
    calls.push([action, appid, opts.headers['X-Frame-Device']]);
    const result = action === 'status' ? p.status(appid) : { message: 'Done' };
    return { ok: true, json: async () => result };
  };
  vm.runInContext(cut('// ---- VR mod (UEVR)', '// ---- Android display'), p.c);
  p.hooks.dropMod = p.c.dropMod;
  p.status = appid => ({ appid: +appid, eligible: true, prefix: true, installed: true, running: false });
  return Object.assign(p, { calls });
}
for (const delayed of [false, true]) test(`a late name retires ${delayed ? 'pending' : 'visible'} VR mod actions, even for the same app`, async () => {
  const p = modPage(), status = p.status;
  let release;
  if (delayed) p.status = () => new Promise(done => { release = done; });
  const first = p.open('7'); await tick();
  if (!delayed) {
    assert.equal(p.els.modRemove.hidden, false);
    await p.els.modRemove.onclick();
    assert.equal(p.calls.length, 1, 'wait for a named headset before changing a mod');
  }
  p.on('B');
  assert.equal(p.els.modDlg.open, false);
  for (const id of ['modInstall', 'modStart', 'modRemove']) await p.els[id].onclick();
  assert.deepEqual(p.calls, [['status', '7', undefined]]);
  p.status = id => ({ ...status(id), installed: false });
  await p.open('7');
  if (delayed) release(status('7'));
  await first;
  assert.equal(p.els.modRemove.hidden, true);
  assert.equal(p.els.modInstall.hidden, false);
  await p.els.modInstall.onclick();
  assert.deepEqual(p.calls.slice(1), [['status', '7', 'B'], ['install', '7', 'B'], ['status', '7', 'B']]);
});

test('a wrong app or failed mod refresh cannot authorize another change', async () => {
  const p = modPage(), status = p.status;
  p.on('B'); p.status = () => status('8'); await p.open('7');
  assert.equal(p.els.modRemove.hidden, true);
  await p.els.modRemove.onclick();
  p.status = status; await p.open('7');
  p.status = () => Promise.reject(Error('Offline'));
  await p.els.modRemove.onclick(); await p.els.modRemove.onclick();
  assert.equal(p.els.modRemove.hidden, true);
  assert.deepEqual(p.calls.filter(([a]) => a !== 'status'), [['uninstall', '7', 'B']]);
});

for (const from of [null, 'A']) test(`identifying B after ${from || 'fallback'} retires pending and visible session and phone controls`, async () => {
  const p = latePage(), { connUI, window } = p.c;
  if (from) p.on(from);
  const resets = [];
  window.framePhoneCard = { reset: () => resets.push('phone') };
  window.frameTravelCard = { reset: () => resets.push('travel') };
  const { sessionMinutes, sessionCancel, comfortStatus } = Object.assign(p.els, {
    sessionMinutes: { value: '42', defaultValue: '30' }, sessionCancel: {}, comfortStatus: {}, sessionStart: {},
  });
  const session = { id: 'A', active: true, remaining: 600 };
  connUI.renderComfort(session);
  assert.equal(sessionCancel.disabled, false);
  let reply;
  const old = p.c.api;
  p.c.api = (url, ...args) => url === '/api/comfort' ? new Promise(done => { reply = done; }) : old(url, ...args);
  const stale = connUI.pollComfort(true);
  const finishOld = reply;
  p.on('B');
  assert.equal(sessionCancel.disabled, true);
  assert.deepEqual(resets, ['phone', 'travel']);
  const fresh = connUI.pollComfort(true);
  // Release the newer read first, then check that the old one cannot replace it.
  reply({ ...session, id: 'B', remaining: 3600 });
  await fresh;
  assert.match(comfortStatus.textContent, /60 min/);
  assert.equal(sessionCancel.disabled, false);
  finishOld(session);
  await stale;
  assert.match(comfortStatus.textContent, /60 min/);
});

test('an inactive comfort draft survives late identification', () => {
  const p = latePage();
  p.els.sessionMinutes = { value: '42', defaultValue: '30' };
  p.c.connUI.renderComfort({ active: false });
  p.on('B');
  assert.equal(p.els.sessionMinutes.value, '42');
});

test('fresh Installed status restores Steam detail actions without an owned-list read', async () => {
  const p = latePage(), { connUI, window } = p.c, { els } = p;
  Object.assign(els, { steamDetail: { open: true }, steamDetailOwnership: {}, steamDetailActions: {} });
  const store = StoreUI.mount({ $: id => els[id], window, shared: connUI.shared, bind: false });
  window.frameStoreUI = store;
  p.hooks.dropStoreLists = store.dropLists;
  store.gm.detail = { id: 7, name: 'Puzzle' };
  p.on('B');
  assert.doesNotMatch(els.steamDetailActions.innerHTML, /data-launch|data-mod/);
  p.c.api = async () => ({ games: [{ appid: '7', name: 'Puzzle' }] });
  await connUI.refresh();
  assert.equal(els.steamDetailOwnership.textContent, 'Installed on Frame');
  assert.match(els.steamDetailActions.innerHTML, /data-launch="7"/);
  assert.match(els.steamDetailActions.innerHTML, /data-mod="7"/);
});

for (const next of ['A', 'B']) test(`a pending phone privacy choice follows headset A only across a route change to ${next}`, async () => {
  const p = page(), { connUI, window } = p.c;
  p.on('A');
  const els = {}, writes = [], off = { enabled: false, privacy: 'full' };
  let reply;
  const card = window.framePhoneCard = require('../ui/phone-ui.js').mount({
    document: { getElementById: id => els[id] ??= { addEventListener(type, fn) { this[type] = fn; } }, querySelectorAll: () => [] },
    location: { hash: '#phone' }, online: () => true, setTimer: () => 1, clearTimer() {},
    api: async (_, body) => { if (body.action !== 'status') writes.push(body); return reply || off; },
  });
  await card.refresh();
  els.phonePrivacy.value = 'app'; els.phonePrivacy.change();
  let finish;
  reply = new Promise(done => { finish = done; });
  const stale = card.refresh();
  connUI.onConnection({ ...state(next), route_generation: 2 });
  assert.equal(els.phoneToggle.disabled, true);
  reply = null;
  await card.refresh();
  finish({ enabled: true, privacy: 'full' }); await stale;
  await els.phoneToggle.click();
  assert.deepEqual(writes, [{ action: 'enable', privacy: next === 'A' ? 'app' : 'full' }]);
});

for (const installed of [true, false]) test(`a status refresh keeps pending Steam ${installed ? 'Play' : 'Install'} disabled`, async () => {
  const p = page(), { connUI, window } = p.c, { els } = p;
  p.on('A');
  const actions = els.steamDetailActions = {};
  els.steamDetail = { open: true }; els.steamDetailBody = {};
  const store = window.frameStoreUI = StoreUI.mount({ $: id => els[id], window, shared: connUI.shared, bind: false,
    api: async () => ({ game: { description: 'Details' } }) });
  const game = { id: 7, name: 'Puzzle', installed };
  Object.assign(store.gm, { country: 'AU', owned: [game], byId: new Map([[7, game]]) });
  await store.openSteamDetail(7);
  // act() sets the button's disabled property, which also changes its serialized HTML.
  const buttons = store.gameButtons(7, game.name, false, true);
  actions.innerHTML = buttons.replace('<button ', '<button disabled="" ');
  p.c.api = async () => ({ games: installed ? [{ appid: '7', name: game.name }] : [] });
  await connUI.refresh();
  assert.match(actions.innerHTML, /disabled/);
  store.gm.byId.set(7, { ...game, installed: !installed });
  await connUI.refresh();
  assert.match(actions.innerHTML, installed ? /data-gm="install"/ : /data-launch="7"/);
});

for (const installed of [true, false]) test(`late Steam details keep the pending ${installed ? 'Play' : 'Install'} button until completion`, async () => {
  const game = { id: 7, name: 'Puzzle', installed };
  const selector = installed ? '[data-launch]' : '[data-gm="install"]';
  let button, reply;
  const els = { steamDetail: { open: true }, steamDetailBody: {
    set innerHTML(html) {
      const current = button = { dataset: installed ? { launch: '7' } : { id: '7' }, disabled: false, replaceWith(old) { button = old; } };
      els.steamDetailActions = { querySelector: query => query === selector ? current : null };
      this.html = html;
    },
  } };
  const store = StoreUI.mount({ $: id => els[id], bind: false, api: () => new Promise(done => { reply = done; }) });
  Object.assign(store.gm, { country: 'AU', owned: [game], byId: new Map([[7, game]]) });
  const result = store.openSteamDetail(7);
  const pending = button; pending.disabled = true;
  reply({ game: { description: 'New details', categories: ['VR Only'] } }); await result;
  assert.match(els.steamDetailBody.html, /New details/);
  assert.doesNotMatch(els.steamDetailBody.html, /data-mod=/);
  assert.equal(button.disabled, true);
  pending.disabled = false;
  assert.equal(button.disabled, false);
});

for (const changed of [false, true]) test(`late identification keeps the density draft ${changed ? 'without retargeting it' : 'and focus on the matching instance'}`, async () => {
  const p = latePage(), {c, els} = p, reads = [], posts = [];
  const $ = id => els[id] ??= { addEventListener() {}, classList: {remove() {}} };
  Object.assign(c, { $, esc: String, log() {}, toast() {}, act: (_, run) => run() });
  const field = $('dispDpi');
  field.value = '';
  c.document.activeElement = field;
  for (const [node, prop] of [[$('dispCtl'), 'hidden'], [field, 'disabled']])
    Object.defineProperty(node, prop, {set(value) { if (value) c.document.activeElement = c.document.body; }});
  c.document.querySelectorAll = sel => sel.includes('#dispDpiSet') ? [field, $('dispDpiSet')] : [];
  const api = c.api;
  c.api = (url,body,...rest) => {
    if (url === '/api/android/displays') return new Promise(resolve => reads.push(resolve));
    if (url === '/api/android/display') { posts.push(body); return Promise.resolve({}); }
    return api(url,body,...rest);
  };
  vm.runInContext(cut('const disp = ', '// ---- compatibility reports:'), c);
  p.hooks.getDisp = () => vm.runInContext('disp', c);
  p.hooks.renderDisplay = c.renderDisplay;
  const instance = {port:5555, container:'example', physicalDensity:240};
  const first = c.loadDisplays();
  reads.shift()({instances:[instance]});
  await first;
  c.document.activeElement = field;
  field.value = '315';
  field.oninput?.();
  const stale = c.loadDisplays();
  p.on('A');
  $('dispDpiSet').onclick();
  const latest = c.loadDisplays();
  reads.pop()({instances:[{...instance, port:5556}, {...instance, container:changed ? 'other' : 'example'}]});
  await latest;
  reads.shift()({instances:[{...instance,physicalDensity:300}]});
  await stale;
  assert.equal(field.value,'315');
  assert.equal(c.document.activeElement,field);
  assert.equal(posts.length,0);
  if (changed) {
    assert.equal($('dispSel').value,'');
    $('dispDpiSet').onclick();
    assert.equal(posts.length,0);
    $('dispSel').onchange({target:{value:'5556'}});
  }
  $('dispDpiSet').onclick();
  assert.deepEqual(posts.map(b=>[b.port,b.density]),[[changed ? 5556 : 5555,315]]);
  p.on('B');
  const other = c.loadDisplays();
  reads.shift()({instances:[instance]});
  await other;
  assert.equal(String(field.value),'240');
});

function inventoryPage(confirm, runJob) {
  const p = latePage(), lists = [], jobs = [], writes = [], installing = new Set();
  const app = { package:'org.player', name:'Player', title:'Player', id:'1', source:'fdroid', downloadable:true };
  const box = () => ({ dataset:{}, addEventListener(name,handler) {this[name]=handler;},
    showModal(){this.open=true;},close(){this.open=false;} });
  const els = Object.fromEntries(['appDetail','detailBody','detailInstall','searchGrid','questApps','questData',
    'questOlder','questProgress','questState','metaApps','metaOlder','metaProgress','metaState'].map(id=>[id,box()]));
  const hero = {dataset:{heroInstall:'0'}};
  els.searchGrid.querySelector = selector => selector === '[data-hero-install]' ? hero : null;
  const store = StoreUI.mount({ $:id=>els[id], window:p.c.window, installing,
    shared:{get devGen(){return vm.runInContext('devGen',p.c);}},
    confirm: () => {confirm?.(p,store); return true;},
    api: async (path, body, device=p.c.window.connDevice) => {
      if (body) { writes.push([path,body.action,device]); return {job:'test'}; }
      if (path === '/api/android') return new Promise((resolve,reject)=>lists.push({resolve,reject}));
      if (path === '/api/quest') return {quest:{serial:'usb'},apps:[app]};
      return {};
    },
    runJob: runJob || (async (_,key,start) => { jobs.push(key); installing.add(key); await start(); return new Promise(()=>{}); }),
  });
  p.hooks.dropStoreLists = store.dropLists;
  p.hooks.clearStoreOnSwitch = store.clearOnSwitch;
  store.sourceState.apps = [{name:app.name,offers:[app]}];
  store.metaLib.connected = true; store.metaLib.apps = [app];
  store.androidApps = [app];
  store.renderStore(); store.renderMetaApps();
  function click(id,selector,dataset={},connected=true) {
    const button = {dataset,isConnected:connected};
    const target = {closest:query=>query.split(',').includes(selector) ? button : null};
    return (els[id].click || els[id].onclick)({target});
  }
  return {p,store,els,app,lists,jobs,writes,hero,click};
}

for (const named of [false,true]) for (const kind of ['featured','details','Meta','Quest']) {
  test(`${kind} checks the inventory after ${named ? 'switching' : 'late naming'} before starting work`, async () => {
    const {p,store,els,app,lists,jobs,writes,hero,click} = inventoryPage();
    if (named) {
      p.on('A');
      const first = store.loadAndroid(); lists.shift().resolve({apps:[app]}); await first;
      await store.loadQuest();
      assert.match(els.questApps.innerHTML,/Import again/);
    }
    p.on('B');
    const loading = store.loadAndroid();
    if (!named) await store.loadQuest();
    const attempt = () => {
      if (kind === 'featured') return click('searchGrid','[data-hero-install]',{heroInstall:'0'});
      if (kind === 'details') return click('detailBody','#detailInstall');
      if (kind === 'Meta') return click('metaApps','[data-meta-install]',{metaInstall:'1'});
      return click('questApps','[data-quest-import]',{questImport:app.package});
    };
    if (kind === 'details') await store.openStoreApp(0);
    void attempt();
    assert.deepEqual(jobs,[]);
    assert.deepEqual(writes,[]);
    assert.equal(lists.length,1);
    assert.ok(hero.disabled);
    assert.doesNotMatch(els.questApps.innerHTML,/On the Frame|data-quest-import/);
    assert.doesNotMatch(els.metaApps.innerHTML,/On the Frame|data-meta-install/);
    lists.shift().resolve({apps:[app]}); await loading;
    assert.match(els.questApps.innerHTML,/On the Frame/);
    assert.match(els.questApps.innerHTML,/Import again/);
    assert.match(els.metaApps.innerHTML,/Install again/);
    if (kind === 'featured' || kind === 'details') {
      void attempt();
      assert.equal(store.installedPackage,app.package);
      assert.deepEqual(jobs,[]);
    } else {
      void attempt(); void attempt();
      assert.deepEqual(jobs,[kind === 'Meta' ? 'meta:1' : 'quest:org.player']);
      assert.deepEqual(writes,[[kind === 'Meta' ? '/api/meta' : '/api/quest',kind === 'Meta' ? 'install' : 'import','B']]);
    }
  });
}

for (const id of ['questApps','metaApps','detailBody','searchGrid']) test(`${id} offers only a read after an incomplete or failed inventory`, async () => {
  const {p,store,els,lists,jobs,writes,click} = inventoryPage();
  p.on('A'); await store.loadQuest(); await store.openStoreApp(0);
  const load = store.loadAndroid();
  lists.shift().resolve({apps:[{}]}); await load;
  const retry = () => id === 'detailBody' ? click(id,'#detailInstall') : id === 'searchGrid'
    ? click(id,'[data-hero-install]',{heroInstall:'0'}) : click(id,'[data-check-android]',{checkAndroid:''});
  for (const fail of [true,false]) {
    assert.equal(els.detailInstall.textContent,'Check installed apps');
    assert.match(els.questApps.innerHTML,/Check installed apps/);
    assert.match(els.metaApps.innerHTML,/Check installed apps/);
    void retry(); void retry();
    assert.equal(lists.length,1);
    if (fail) lists.shift().reject(Error('offline')); else lists.shift().resolve({apps:[]});
    await tick();
  }
  assert.deepEqual(jobs,[]); assert.deepEqual(writes,[]);
  assert.match(els.questApps.innerHTML,/>Import</);
  assert.match(els.metaApps.innerHTML,/>Install</);
  assert.equal(els.detailInstall.textContent,'Install on the Frame');
});

test('a switch during Meta install confirmation and stale Quest buttons cannot retarget a job', async () => {
  const {p,store,app,lists,jobs,writes,click} = inventoryPage(p=>p.on('B'));
  p.on('A'); await store.loadQuest();
  const first = store.loadAndroid(); lists.shift().resolve({apps:[]}); await first;
  void click('metaApps','[data-meta-install]',{metaInstall:'1',test:'1'});
  const second = store.loadAndroid(); lists.shift().resolve({apps:[app]}); await second;
  void click('questApps','[data-quest-import]',{questImport:app.package},false);
  void click('metaApps','[data-meta-install]',{metaInstall:'1'},false);
  void click('searchGrid','[data-hero-install]',{heroInstall:'0'},false);
  assert.deepEqual(jobs,[]); assert.deepEqual(writes,[]);
  assert.match(store.quest.serial,/usb/);
});

test('a USB scan can finish across a switch, but a Quest import stays with its original Frame', async () => {
  const p = latePage();
  p.on('A');
  const scan = p.c.api('/api/quest');
  const importing = p.c.api('/api/quest', {action:'import',package:'org.player'}).catch(e=>e);
  p.on('B');
  assert.equal((await importing).stale,true);
  assert.equal((await scan).url,'/api/quest');
  assert.deepEqual(p.sent.filter(([,path])=>path==='/api/quest'),[['GET','/api/quest','A'],['POST','/api/quest','A']]);
});

test('Quest badges follow the latest inventory even when the previous Frame answers last', async () => {
  const {p,store,els,app,lists} = inventoryPage();
  p.on('A');
  const old = store.loadAndroid();
  await store.loadQuest();
  p.on('B');
  const current = store.loadAndroid();
  lists.pop().resolve({apps:[]}); await current;
  lists.shift().resolve({apps:[app]}); await old;
  assert.match(els.questApps.innerHTML,/>Import</);
  assert.doesNotMatch(els.questApps.innerHTML,/On the Frame|Import again/);
  assert.doesNotMatch(els.metaApps.innerHTML,/On the Frame|Install again/);
});

for (const kind of ['featured','Meta','Quest']) test(`${kind} cannot start an old action after switching away and back`, async () => {
  let send;
  const {p,store,app,lists,writes,click} = inventoryPage(null, (_,key,start) => {
    send = start;
    return new Promise(()=>{});
  });
  p.on('A'); await store.loadQuest();
  const read = store.loadAndroid(); lists.shift().resolve({apps:[]}); await read;
  if (kind === 'featured') click('searchGrid','[data-hero-install]',{heroInstall:'0'});
  if (kind === 'Meta') void click('metaApps','[data-meta-install]',{metaInstall:'1'});
  if (kind === 'Quest') void click('questApps','[data-quest-import]',{questImport:app.package});
  assert.equal(typeof send,'function');
  p.on('B'); p.on('A');
  const latest = store.loadAndroid(); lists.shift().resolve({apps:[]}); await latest;
  await assert.rejects(async () => send(), /current headset/);
  assert.deepEqual(writes,[]);
});

for (const when of ['before reconnect','during refresh','after refresh']) test(`same Frame with a new route retires Android reads arriving ${when}`, async () => {
  const {p,store,app,els,hero,lists,click,jobs,writes} = inventoryPage();
  const conn = p.c.connUI;
  els.andApps = {setAttribute(key,value){this[key]=value;}};
  p.hooks.invalidateAndroid = store.invalidateAndroid;
  p.hooks.loadAndroid = store.loadAndroid;
  const event = (phase,route_generation) => conn.onConnection({...state('A'),phase,route_generation});
  event('connected',1); await tick();
  assert.equal(lists.length,1);
  const old = lists.shift();
  await store.loadQuest(); await store.openStoreApp(0);
  assert.ok(hero.disabled && els.detailInstall.disabled);
  event('connecting',2);
  const stale = async () => {old.resolve({apps:[]}); await tick();};
  if (when === 'before reconnect') await stale();
  assert.ok(conn.tabDirty.android);
  assert.equal(els.andApps['aria-busy'],'false');
  assert.equal(els.detailInstall.textContent,'Check installed apps');
  event('connected',2); await tick();
  assert.equal(lists.length,1);
  if (when === 'during refresh') await stale();
  assert.equal(els.andApps['aria-busy'],'true');
  assert.ok(hero.disabled && els.detailInstall.disabled);
  void click('detailBody','#detailInstall');
  void click('metaApps','[data-meta-install]',{metaInstall:'1'});
  void click('questApps','[data-quest-import]',{questImport:app.package});
  assert.deepEqual(jobs,[]);
  lists.shift().resolve({apps:[app]}); await tick();
  if (when === 'after refresh') await stale();
  assert.equal(els.detailInstall.textContent,'View installed app');
  assert.equal(hero.textContent,'View installed app');
  assert.match(els.metaApps.innerHTML,/Install again/);
  assert.match(els.questApps.innerHTML,/Import again/);
  click('detailBody','#detailInstall');
  assert.equal(store.installedPackage,app.package);
  assert.deepEqual(writes,[]);
  assert.deepEqual(jobs,[]);
});

test('a pending install stays unique across a route change and only a fresh list can finish it', async () => {
  let finish, starts = 0;
  const {p,store,app,lists,els} = inventoryPage(null, () => {
    starts++;
    return new Promise(done => { finish = done; });
  });
  p.hooks.invalidateAndroid = store.invalidateAndroid;
  p.hooks.loadAndroid = store.loadAndroid;
  const event = route_generation => p.c.connUI.onConnection({...state('A'),phase:'connected',route_generation});
  event(1); await tick();
  lists.shift().resolve({apps:[]}); await tick();
  await store.openStoreApp(0);
  const job = store.installStoreApp();
  event(2); await tick();
  lists.shift().resolve({apps:[]}); await tick();
  void store.installStoreApp();
  assert.equal(starts,1);
  finish({package:app.package,game_data:true}); await tick();
  assert.equal(lists.length,1);
  const old = lists.shift();
  event(3); await tick();
  old.resolve({apps:[]}); await job;
  assert.equal(els.detailInstall.disabled,true);
  lists.shift().reject(Error('offline')); await tick();
  assert.equal(els.detailInstall.textContent,'Check installed apps');
  const retry = store.installStoreApp();
  lists.shift().resolve({apps:[app]}); await retry;
  assert.equal(els.detailInstall.textContent,'View installed app');
  assert.equal(starts,1);
});

function typingPage(p,padUsed=null,hooks={},toast=()=>{}) {
  const events = {}, polls = [], posts = [], timers = [], deadlines = [], checks = [], saved = [], captures = [];
  const listen = (id,name,fn) => {events[id + name] = fn;};
  const element = id => ({value:'',focus(){},classList:{toggle(){},remove(){}},
    addEventListener:(name,fn)=>listen(id,name,fn)});
  for (const id of ['padOn','padState','padArea','padType','padBody','padHint','ctrlType','viewer',
                    'ctrlKeys','ctrlBadge','ctrlPending','ctrlPendingMessage','ctrlResume','ctrlCheckFocus','ctrlDiscard']) p.els[id] = element(id);
  const doc = {...element('doc'),activeElement:p.els.viewer,exitPointerLock(){this.pointerLockElement=null;}};
  p.els.padArea.requestPointerLock = () => {};
  const win = p.c.window;
  win.frameApp = {captureKeys:on=>captures.push(on)};
  const input = InputPad.mount({document:doc,window:win,$:id=>p.els[id],api:(...args)=>p.c.api(...args),
    hooks,toast,shared:p.c.connUI.shared,
    setTimeout(fn,ms){ (ms>=10000?deadlines:timers).push(fn); return fn; },
    clearTimeout(fn){const i=deadlines.indexOf(fn); if(i!==-1)deadlines.splice(i,1);},requestAnimationFrame(){},
    clientPreferences:{ready:Promise.resolve(),get:()=>padUsed,set:key=>saved.push(key)}});
  p.hooks.padReset = input.padReset;
  p.hooks.ctrlReset = input.ctrlReset;
  const fetch = p.c.fetch;
  p.c.fetch = (url,opts) => {
    if (!/^\/api\/(input|touch|panels)/.test(url)) return fetch(url,opts);
    const target = opts.headers['X-Frame-Device'] || '';
    const batch = opts.body ? JSON.parse(opts.body).events : [];
    return new Promise((resolve,reject) => (url==='/api/panels'?checks:opts.body ? posts : polls).push({
      target, count:batch.length, batch, disconnect:()=>reject(Error('connection closed')),
      reply:(body,status=200)=>resolve(Response.json(body,{status})),
      truncate:()=>resolve(new Response('{"state":"',{status:200})),
    }));
  };
  const type = () => events.padTypebeforeinput({preventDefault(){},inputType:'insertText',data:'x'});
  return {input,events,doc,posts,polls,timers,deadlines,checks,captures,saved,type};
}

test('fallback never accepts typing or capture for an unidentified headset', async () => {
  const p = latePage(), f = typingPage(p);
  const init = f.input.initFromPreferences();
  await tick();
  f.polls[0]?.reply({state:'starting'});
  await init;
  f.type(); f.type();
  f.input.ctrlToggle(true);
  f.input.ctrlText('x');
  const held = f.timers.at(-1)?.();
  await tick();
  const old = f.polls.at(-1);
  p.on('B');
  old?.reply({state:'off'}); await tick();
  if (f.polls.at(-1) !== old) f.polls.at(-1).reply({state:'ready'});
  await held; await tick();
  assert.equal(f.posts.length,0);
  assert.equal(f.polls.length,0);
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.input.pad.captured,false);
  assert.equal(f.captures.includes(true),false);
  assert.deepEqual(f.saved,[]);
  assert.equal(p.els.padOn.disabled,false);
  const start = f.input.padStart();
  f.polls[0].reply({state:'ready'}); await start;
  assert.equal(f.posts.length,0);
  f.type(); assert.equal(f.posts[0].target,'B');
});

test('unidentified keyboard explains the wait and leaves no input pending for the first name', async () => {
  const p = latePage(), f = typingPage(p);
  await f.input.padShow({state:'ready'});
  assert.match(p.els.padState.textContent,/headset|Devices/i);
  assert.ok(p.els.padType.disabled && p.els.padOn.disabled);
  f.type(); f.type();
  f.posts[0]?.reply({sent:true,state:'ready'});
  p.on('A'); await tick();
  assert.equal(f.posts.length,0);
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(p.els.padType.disabled,false);
});

for (const back of [false,true]) test(`delayed input and capture callbacks cannot follow a switch, return to A: ${back}`, async () => {
  const p = latePage(), f = typingPage(p);
  p.on('A');
  f.input.padShow({state:'ready'});
  f.events.padAreapointerdown({pointerType:'mouse',button:0});
  f.events.padTypecompositionstart?.({});
  f.type(); f.type();
  assert.equal(f.posts.length,1);
  assert.equal(f.input.pad.queue.length,1);
  p.on('B'); if (back) p.on('A');
  f.input.padShow({state:'ready'});
  f.posts[0].reply({sent:false,state:'ready'});
  f.events.padTypecompositionend({data:'x'});
  f.doc.pointerLockElement = p.els.padArea;
  f.events.docpointerlockchange();
  await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.input.pad.captured,false);
  assert.equal(f.doc.pointerLockElement,null);
  f.type();
  assert.equal(f.posts.length,2);
  assert.equal(f.posts[1].target,back?'A':'B');
});

for (const named of [true,false]) test(`typing during keyboard startup stays on its original target, named: ${named}`, async () => {
  const p = page({marked:named}), f = typingPage(p);
  p.begin();
  const init = f.input.initFromPreferences();
  if (named) p.on('A');
  await tick();
  const target = named?'A':'';
  assert.equal(f.polls[0].target,target);
  f.polls[0].reply({state:'starting'}); await init;
  f.type(); f.type();
  assert.equal(f.posts.length,0);
  const poll = f.timers.at(-1)();
  f.polls.at(-1).reply({state:'ready'}); await poll;
  assert.deepEqual(f.posts.map(post=>[post.target,post.count]),[[target,2]]);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.input.pad.queue.length,0);
});

test('old keyboard poll and late startup cannot enable capture or send queued keys on another Frame', async () => {
  const p = latePage(), f = typingPage(p);
  p.on('A');
  const startup = f.input.padStart();
  const start = f.polls.shift();
  f.type();
  const check = f.timers.at(-1)(), poll = f.polls.shift();
  p.on('B');
  start.reply({state:'ready'}); poll.reply({state:'ready'});
  await startup; await check;
  assert.equal(f.input.pad.state,'off');
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.posts.length,0);
  assert.deepEqual(f.saved,[]);
  assert.equal(f.captures.includes(true),false);
});

test('capture and completed text composition work on the named headset only', async () => {
  const p = latePage(), f = typingPage(p);
  p.on('A');
  f.input.padShow({state:'ready'});
  f.events.padAreapointerdown({pointerType:'mouse',button:0});
  f.doc.pointerLockElement = p.els.padArea;
  f.events.docpointerlockchange();
  assert.equal(f.input.pad.captured,true);
  f.input.ctrl.on=true;
  f.events.ctrlTypecompositionstart();
  p.on('B');
  assert.equal(f.captures.at(-1),false);
  f.input.ctrl.on=true;
  f.events.ctrlTypecompositionend({data:'x'});
  assert.equal(f.posts.length,0);
  f.input.padShow({state:'ready'});
  f.events.padTypecompositionstart();
  f.events.padTypecompositionend({data:'x'});
  assert.deepEqual(f.posts.map(post=>[post.target,post.count]),[['B',1]]);
});

for (const status of [409,503]) test(`failed keyboard poll ${status} disables typing until an explicit retry or a switch`, async () => {
  const p=latePage(), f=typingPage(p);
  p.on('A');
  const start=f.input.padStart();
  f.polls.shift().reply({state:'starting'}); await start;
  const poll=f.timers.at(-1)();
  f.polls.shift().reply({error:'Check the selected headset.'},status);
  await poll;
  assert.equal(f.input.pad.state,'error');
  assert.notEqual(p.els.padState.textContent,'On');
  assert.equal(p.els.padType.disabled,true);
  assert.equal(p.els.padOn.hidden,false);
  f.type();
  assert.equal(f.polls.length,0);
  assert.equal(f.posts.length,0);
  if (status===409) p.on('B');
  const retry=p.els.padOn.onclick();
  const request=f.polls.shift();
  assert.equal(request.target,status===409?'B':'A');
  request.reply({state:'ready'}); await retry;
  assert.equal(p.els.padType.disabled,false);
  assert.equal(f.posts.length,0);
  f.type();
  assert.equal(f.posts[0].target,request.target);
});

test('a failed saved-keyboard status check cannot start the helper automatically', async () => {
  const p=latePage(), f=typingPage(p,'1');
  p.on('A');
  const init=f.input.initFromPreferences();
  await tick();
  f.polls.shift().reply({error:'Check the selected headset.'},409);
  await init;
  assert.equal(f.polls.length,0);
  assert.equal(p.els.padType.disabled,true);
  assert.equal(f.posts.length,0);
});

test('a rejected touch status ends capture without replaying the start', async () => {
  const p=latePage(), f=typingPage(p);
  p.on('A');
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'starting'}); await tick();
  const poll=f.timers.shift()();
  f.polls.shift().reply({error:'Check the selected headset.'},409);
  await poll;
  assert.equal(f.input.ctrl.on,false);
  assert.equal(f.captures.at(-1),false);
  assert.equal(f.polls.length,0);
  assert.equal(f.posts.length,0);
});

test('a delayed keyboard start cannot override a rejected poll or flush the waiting keys', async () => {
  const p=latePage(), f=typingPage(p);
  p.on('A');
  const starting=f.input.padStart(), reply=f.polls.shift();
  f.type();
  const checking=f.timers.shift()();
  f.polls.shift().reply({error:'Check the selected headset.'},409);
  await checking;
  reply.reply({state:'ready'}); await starting;
  assert.equal(f.posts.length,0);
  assert.equal(p.els.padType.disabled,true);
  p.on('B');
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.posts.length,0);
});

for (const bad of ['truncated', null, {}, {state:'unknown'}, {state:'ready',queued:-1}, {state:'ready',focus:{}},
                   {state:'ready',sent:'false'}, {state:'ready',error:'incomplete'}]) {
  test(`an unreadable keyboard poll retires the start until explicit retry: ${JSON.stringify(bad)}`, async () => {
    const p=latePage(), f=typingPage(p);
    p.on('A');
    const start=f.input.padStart(), delayed=f.polls.shift();
    f.type();
    const poll=f.timers.shift()(), check=f.polls.shift();
    if (bad==='truncated') check.truncate(); else check.reply(bad);
    await poll;
    delayed.reply({state:'ready',focus:7}); await start;
    assert.equal(f.posts.length,0);
    assert.equal(f.saved.length,0);
    assert.equal(f.input.pad.queue.length,1);
    assert.equal(p.els.padOn.textContent,'Try again');
    assert.equal(p.els.padType.disabled,true);
    f.type();
    assert.equal(f.polls.length,0);
    const retry=p.els.padOn.onclick();
    f.polls.shift().reply({state:'ready',sent:false}); await retry;
    assert.deepEqual(f.saved,['padUsed']);
    assert.deepEqual(f.posts.map(r=>[r.target,r.count]),[['A',1]]);
    f.posts[0].reply({state:'ready',sent:true}); await tick();
    assert.equal(f.input.pad.queue.length,0);
    assert.equal(f.posts.length,1);
    assert.equal(p.els.padType.disabled,false);
  });
}

for (const back of [false,true]) test(`a broken keyboard check cannot release waiting text after switching, return: ${back}`, async () => {
  const p=latePage(), f=typingPage(p);
  p.on('A');
  const start=f.input.padStart(), delayed=f.polls.shift();
  f.type();
  const poll=f.timers.shift()();
  f.polls.shift().truncate(); await poll;
  assert.equal(f.input.pad.state,'error');
  p.on('B'); if (back) p.on('A');
  const manual=f.input.padStart();
  f.polls.shift().reply({state:'ready'}); await manual;
  delayed.reply({state:'ready'}); await start;
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.posts.length,0);
  assert.deepEqual(f.saved,['padUsed']);
});

test('broken keyboard initialization and starts never save or auto-start the keyboard',async()=>{
  const p=latePage(), f=typingPage(p,'1');
  p.on('A');
  const init=f.input.initFromPreferences(); await tick();
  f.polls.shift().truncate(); await init;
  assert.equal(p.els.padType.disabled,true);
  assert.equal(f.polls.length,0);
  const failed=p.els.padOn.onclick();
  const waiting=f.timers.at(-1);
  f.polls.shift().truncate(); await failed;
  await waiting();
  assert.equal(f.polls.length,0);
  assert.equal(f.saved.length,0);
  assert.equal(f.input.pad.state,'error');
});

test('an unknown input delivery is not sent twice and unsent text waits for explicit retry', async () => {
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'});
  f.type(); f.type();
  f.posts[0].reply({state:'ready'}); await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.input.pad.state,'error');
  assert.equal(f.input.pad.queue.length,1);
  const retry=p.els.padOn.onclick();
  f.polls.shift().reply({state:'ready'}); await retry;
  assert.deepEqual(f.posts.map(r=>[r.target,r.count]),[['A',1],['A',1]]);
  f.posts[1].truncate(); await tick();
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.posts.length,2);
});

for (const when of ['start','poll','delivery']) test(`broken touch ${when} stops capture without replay`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A');
  f.input.ctrlToggle(true);
  const start=f.polls.shift();
  if (when==='start') start.truncate();
  else {
    start.reply({state:when==='poll'?'starting':'ready'}); await tick();
    if (when==='poll') {
      const poll=f.timers.shift()(); f.polls.shift().truncate(); await poll;
    } else {
      f.input.ctrlText('x');
      f.posts[0].truncate();
    }
  }
  await tick();
  assert.equal(f.input.ctrl.on,false);
  assert.equal(f.captures.at(-1),false);
  assert.equal(f.input.ctrl.queue.length,0);
  assert.equal(f.timers.length,0);
  assert.equal(f.polls.length,0);
  assert.equal(f.posts.length,when==='delivery'?1:0);
});

test('after a broken poll only Try again can resume waiting typing',async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A');
  const start=f.input.padStart();
  f.polls.shift().reply({state:'starting'}); await start;
  f.type();
  const poll=f.timers.at(-1)();
  f.polls.shift().truncate(); await poll;
  f.events.padAreapointerdown({pointerType:'mouse',button:0});
  void f.input.padStart(); // navigation to the typing tool
  assert.equal(f.polls.length,0);
  assert.equal(f.input.pad.queue.length,1);
  const retry=p.els.padOn.onclick();
  f.polls.shift().reply({state:'ready'}); await retry;
  assert.equal(f.posts.length,1);
  f.posts.shift().reply({state:'ready',sent:true}); await tick();
  assert.equal(f.input.pad.queue.length,0);
});

test('after an unreadable touch reply only unsent text waits for Control on the same target',async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A');
  f.input.ctrlToggle(true);
  const delayed=f.polls.shift();
  f.input.ctrlText('x');
  assert.equal(f.posts.length,0);
  delayed.reply({state:'ready',focus:7}); await tick();
  f.input.ctrlText('y');
  f.posts[0].truncate(); await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.input.ctrl.queue.length,1);
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  assert.deepEqual(f.posts.map(r=>[r.target,r.batch]),[['A',[{text:'x'}]],['A',[{text:'y'}]]]);
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.input.ctrl.queue.length,0);
});

test('an unreadable check will not restart possible server-side queued text just by opening the tool',async()=>{
  const p=latePage(), f=typingPage(p,'1');
  p.on('A');
  const init=f.input.initFromPreferences(); await tick();
  f.polls.shift().truncate(); await init;
  void f.input.padStart();
  assert.equal(f.polls.length,0);
  const retry=p.els.padOn.onclick();
  f.polls.shift().reply({state:'error',message:'Unavailable'}); await retry;
  assert.equal(f.saved.length,0);
  assert.equal(f.input.pad.state,'error');
});

for (const kind of ['key','button']) for (const failure of ['truncated','disconnect']) {
  test(`an uncertain Live ${kind} releases before either input path after ${failure}`,async()=>{
    const p=latePage(), f=typingPage(p);
    p.on('A'); f.input.padShow({state:'ready'}); f.input.ctrlToggle(true);
    f.polls.shift().reply({state:'ready',focus:7}); await tick();
    const key={code:'ControlLeft',preventDefault(){},stopPropagation(){}};
    if (kind==='key') f.events.viewerkeydown(key); else f.input.ctrlButton('left',true);
    const down=kind==='key'?{key:29,down:true}:{button:'left',down:true};
    assert.deepEqual(f.posts[0].batch,[down]);
    f.input.ctrlText('q');
    if (failure==='truncated') f.posts[0].truncate(); else f.posts[0].disconnect();
    await tick();
    assert.equal(f.input.ctrl.on,false);
    assert.equal(f.posts.length,2);
    assert.equal(f.posts[1].target,'A');
    assert.deepEqual(f.posts[1].batch,[{...down,down:false}]);
    f.events.viewerkeyup(key); f.events.viewerblur();
    f.type();
    assert.equal(f.posts.length,2);
    f.posts[1].reply({state:'ready',sent:true}); await tick();
    assert.deepEqual(f.posts[2].batch,[{key:'x'}]);
    f.posts[2].reply({state:'ready',sent:true}); await tick();
    f.input.ctrlToggle(true);
    f.polls.shift().reply({state:'ready',focus:7}); await tick();
    assert.deepEqual(f.posts[3].batch,[{text:'q'}]);
    f.posts[3].reply({state:'ready',sent:true}); await tick();
    assert.equal(f.posts.length,4);
  });
}

for (const released of [false,true]) test(`unreadable scroll immediately releases acknowledged controls only, blur first: ${released}`, async () => {
  const p=latePage(), f=typingPage(p);
  p.on('A');
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  const key={code:'ControlLeft',preventDefault(){},stopPropagation(){}};
  f.events.viewerkeydown(key);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  f.input.ctrlButton('left',true);
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  f.input.ctrlSend([{scroll:[0,2]}]);
  f.input.ctrlText('x');
  f.input.ctrlClick('right');
  if (released) f.events.viewerblur();
  f.posts[2].truncate(); await tick();
  assert.equal(f.input.ctrl.on,false);
  assert.equal(f.posts.length,4);
  const cleanup=f.posts[3];
  assert.equal(cleanup.target,'A');
  assert.deepEqual(cleanup.batch,[{key:29,down:false},{button:'left',down:false}]);
  f.events.viewerkeyup(key); f.events.viewerblur();
  cleanup.reply({state:'ready',sent:true}); await tick();
  assert.equal(f.posts.length,4);
  assert.deepEqual(f.input.ctrl.queue.map(e=>Object.keys(e)),[['text']]);
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  assert.equal(f.posts.length,5);
  assert.equal(f.posts[4].count,1);
  assert.ok(f.posts[4].batch[0].text);
  f.posts[4].reply({state:'ready',sent:true}); await tick();
});

for (const phase of ['before failure','during cleanup']) test(`Live releases never follow a switch away and back ${phase}`, async () => {
  const p=latePage(), f=typingPage(p);
  p.on('A');
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready'}); await tick();
  f.input.ctrlKeyEvent(29,true);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  f.input.ctrlSend([{scroll:[0,2]}]);
  if (phase==='during cleanup') {
    f.posts[1].truncate(); await tick();
    assert.equal(f.posts.length,3);
    assert.deepEqual(f.posts[2].batch,[{key:29,down:false}]);
    assert.equal(f.posts[2].target,'A');
  }
  p.on('B'); p.on('A');
  f.posts.at(-1).truncate(); await tick();
  assert.equal(f.input.ctrl.queue.length,0);
  assert.equal(f.posts.length,phase==='during cleanup'?3:2);
});

for (const failure of ['disconnect','truncated','server error','refused']) test(`keyboard retry after ${failure} sends only known unsent input`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'});
  f.input.padText('x'); f.input.padText('y');
  const first=f.posts[0];
  if (failure==='disconnect') first.disconnect();
  else if (failure==='truncated') first.truncate();
  else first.reply({error:'request failed'},failure==='refused'?409:500);
  await tick();
  assert.equal(f.input.pad.state,'error');
  assert.equal(f.posts.length,1);
  if (failure!=='refused') assert.match(p.els.padHint.textContent,/confirm delivery/);
  const retry=p.els.padOn.onclick();
  f.polls.shift().reply({state:'ready'}); await retry;
  assert.equal(f.posts[1].target,'A');
  assert.deepEqual(f.posts[1].batch.map(e=>e.key),failure==='refused'?['x','y']:['y']);
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.posts.length,2);
});

test('keyboard transport loss preserves releases without replaying a press or click',async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'starting'});
  for (const e of [{keyCode:29,down:true},{singleclick:true},{keyCode:29,down:false},{singlerelease:true}]) f.input.padSend(e);
  f.input.padShow({state:'ready'});
  f.posts[0].disconnect(); await tick();
  assert.deepEqual(f.input.pad.queue,[{keyCode:29,down:false},{singlerelease:true}]);
  p.on('B');
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.posts.length,1);
});

test('an immediate Control restart cannot send waiting text ahead of the release', async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  f.input.ctrlKeyEvent(29,true);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  f.input.ctrlSend([{scroll:[0,2]}]);
  f.input.ctrlText('x');
  f.posts[1].truncate(); await tick();
  assert.deepEqual(f.posts[2].batch,[{key:29,down:false}]);
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  assert.equal(f.posts.length,3);
  f.posts[2].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.posts.length,4);
  assert.equal(f.posts[3].count,1);
  assert.ok(f.posts[3].batch[0].text);
});

test('an unconfirmed cleanup cannot release waiting text even if Control was restarted', async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready'}); await tick();
  f.input.ctrlButton('left',true);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  f.input.ctrlSend([{scroll:[0,2]}]);
  f.input.ctrlText('x');
  f.posts[1].truncate(); await tick();
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready'}); await tick();
  f.posts[2].disconnect(); await tick();
  assert.equal(f.posts.length,3);
  assert.equal(f.input.ctrl.on,false);
  assert.deepEqual(f.input.ctrl.queue[0],{button:'left',down:false});
  assert.ok(f.input.ctrl.queue[1].text);
  p.on('B');
  assert.equal(f.input.ctrl.queue.length,0);
});

test('acknowledged keyup and pointer cancellation leave no cleanup to replay',async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready'}); await tick();
  for (const action of [()=>f.input.ctrlKeyEvent(29,true),()=>f.input.ctrlKeyEvent(29,false),
                        ()=>f.input.ctrlButton('left',true),()=>f.input.ctrlTouchCancel({pointerId:1})]) {
    action();
    f.posts.at(-1).reply({state:'ready',sent:true}); await tick();
  }
  assert.equal(f.posts.length,4);
  f.input.ctrlSend([{scroll:[0,2]}]);
  f.posts[4].truncate(); await tick();
  assert.equal(f.posts.length,5);
  assert.equal(f.input.ctrl.queue.length,0);
  assert.equal(f.input.ctrl.on,false);
});

for (const button of [false,true]) for (const restart of [false,true]) {
  test(`late Control acknowledgement releases ${button?'a button':'a key'} before typing, restart ${restart}`,async()=>{
    const p=latePage(), f=typingPage(p);
    p.on('A'); f.input.ctrlToggle(true);
    const start=f.polls.shift();
    const key={code:'ControlLeft',preventDefault(){},stopPropagation(){}};
    if(button) f.input.ctrlButton('left',true); else f.events.viewerkeydown(key);
    f.input.ctrlText('x');
    start.truncate(); await tick();
    assert.equal(f.input.ctrl.on,false);
    assert.equal(f.posts.length,1);
    f.events.viewerkeyup(key); f.events.viewerblur();
    if(restart){
      f.input.ctrlToggle(true);
      f.polls.shift().reply({state:'ready'}); await tick();
      assert.equal(f.posts.length,1);
    }
    f.posts[0].reply({state:'ready',sent:true}); await tick();
    assert.equal(f.posts.length,2);
    assert.equal(f.posts[1].target,'A');
    assert.deepEqual(f.posts[1].batch,[button?{button:'left',down:false}:{key:29,down:false}]);
    f.events.viewerkeyup(key); f.events.viewerblur();
    f.posts[1].reply({state:'ready',sent:true}); await tick();
    if(!restart){
      assert.equal(f.posts.length,2);
      f.input.ctrlToggle(true);
      f.polls.shift().reply({state:'ready'}); await tick();
    }
    assert.equal(f.posts.length,2);
    assert.equal(p.els.ctrlResume.disabled,false);
    p.els.ctrlResume.onclick();
    assert.equal(f.posts.length,3);
    assert.deepEqual(f.posts[2].batch.map(e=>Object.keys(e)),[['text']]);
    f.posts[2].reply({state:'ready',sent:true}); await tick();
    assert.equal(f.input.ctrl.queue.length,0);
  });
}

for (const back of [false,true]) test(`late Control acknowledgement stays retired on a switch, return ${back}`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.input.ctrlKeyEvent(29,true); f.input.ctrlText('x');
  f.polls.shift().truncate(); await tick();
  p.on('B'); if(back) p.on('A');
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready'}); await tick();
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.input.ctrl.queue.length,0);
  f.input.ctrlText('y');
  assert.equal(f.posts[1].target,back?'A':'B');
  assert.equal(f.posts[1].count,1);
});

for (const failure of ['accepted','lost headers','truncated','refused','starting']) {
  test(`long keyboard paste preserves the complete unsent tail after ${failure}`,async()=>{
    const p=latePage(), f=typingPage(p);
    p.on('A');
    const paste='a\n'.repeat(101)+'END';
    const starting=failure==='starting';
    f.input.padShow({state:starting?'starting':'ready'});
    f.events.padTypebeforeinput({inputType:'insertFromPaste',data:paste,preventDefault(){}});
    assert.equal(f.input.pad.queue.length,starting?203:202);
    if(starting) f.input.padShow({state:'ready'});
    const first=f.posts.shift(), delivered=[];
    if(failure!=='refused') delivered.push(...first.batch);
    if(failure==='lost headers') first.disconnect();
    else if(failure==='truncated') first.truncate();
    else if(failure==='refused') first.reply({state:'error',sent:false});
    else first.reply({state:'ready',sent:true});
    await tick();
    if(!starting && failure!=='accepted'){
      assert.equal(f.posts.length,0);
      assert.equal(f.input.pad.queue.length,failure==='refused'?203:202);
      const retry=p.els.padOn.onclick();
      f.polls.shift().reply({state:'ready'}); await retry;
    }
    while(f.posts.length){
      const post=f.posts.shift();
      assert.equal(post.target,'A');
      assert.ok(post.count>0 && post.count<=200);
      delivered.push(...post.batch);
      post.reply({state:'ready',sent:true}); await tick();
    }
    assert.equal(delivered.map(e=>e.specialKey===12?'\n':e.key).join(''),paste);
    assert.equal(f.input.pad.queue.length,0);
  });
}

test('a second ambiguous paste batch retains releases and later text in order',async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'});
  f.input.padText('a\n'.repeat(250)+'END');
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.posts[1].count,200);
  f.input.padSend({keyCode:29,down:false});
  f.input.padText('last');
  f.posts[1].disconnect(); await tick();
  assert.equal(f.input.pad.queue.length,302);
  const retry=p.els.padOn.onclick();
  f.polls.shift().reply({state:'ready'}); await retry;
  f.posts[2].reply({state:'ready',sent:true}); await tick();
  assert.deepEqual(f.posts.map(r=>r.count),[1,200,200,102]);
  assert.deepEqual(f.posts[3].batch.slice(-3),[{key:'END'},{keyCode:29,down:false},{key:'last'}]);
  f.posts[3].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.input.pad.queue.length,0);
});

test('the keyboard sharing Live Control waits for the late modifier release',async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'}); f.input.ctrlToggle(true);
  f.input.ctrlKeyEvent(29,true);
  f.polls.shift().truncate(); await tick();
  f.type();
  assert.equal(f.posts.length,1);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  assert.deepEqual(f.posts[1].batch,[{key:29,down:false}]);
  assert.equal(f.posts.length,2);
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.posts.length,3);
  assert.deepEqual(f.posts[2].batch,[{key:'x'}]);
  f.posts[2].reply({state:'ready',sent:true}); await tick();
});

for (const refused of [false,true]) test(`a late ${refused?'refused':'uncertain'} press is never replayed on restart`, async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.input.ctrlButton('left',true);
  f.input.ctrlText('x');
  f.polls.shift().truncate(); await tick();
  if (refused) f.posts[0].reply({state:'starting',sent:false});
  else f.posts[0].disconnect();
  await tick();
  assert.equal(f.posts.length,refused?1:2);
  if (!refused) {
    assert.deepEqual(f.posts[1].batch,[{button:'left',down:false}]);
    f.posts[1].reply({state:'ready',sent:true}); await tick();
  }
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready'}); await tick();
  assert.equal(f.posts.length,refused?1:2);
  assert.equal(p.els.ctrlResume.disabled,false);
  p.els.ctrlResume.onclick();
  assert.equal(f.posts.length,refused?2:3);
  assert.deepEqual(f.posts.at(-1).batch,[{text:'x'}]);
  assert.equal(f.posts.flatMap(r=>r.batch).filter(e=>e.down===true).length,1);
});

test('an unconfirmed late modifier release also stops the shared keyboard queue',async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'}); f.input.ctrlToggle(true);
  f.input.ctrlKeyEvent(29,true);
  f.polls.shift().truncate(); await tick();
  f.type();
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  assert.deepEqual(f.posts[1].batch,[{key:29,down:false}]);
  f.posts[1].disconnect(); await tick();
  assert.equal(f.input.pad.state,'error');
  assert.equal(f.input.pad.queue.length,1);
  assert.equal(f.posts.length,2);
  p.on('B');
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.input.ctrl.queue.length,0);
});

for (const restart of [false,true]) test(`a broken start and press still require an up, quick restart: ${restart}`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'}); f.input.ctrlToggle(true);
  f.input.ctrlKeyEvent(29,true);
  f.polls.shift().truncate(); await tick();
  f.events.viewerblur();
  if (restart) {
    f.input.ctrlToggle(true);
    f.polls.shift().reply({state:'ready'}); await tick();
    f.input.ctrlText('q');
  }
  f.type();
  f.posts[0].truncate(); await tick();
  assert.equal(f.posts.length,2);
  assert.deepEqual(f.posts[1].batch,[{key:29,down:false}]);
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  assert.deepEqual(f.posts.slice(2).flatMap(r=>r.batch),restart?[{text:'q'},{key:'x'}]:[{key:'x'}]);
});

for (const back of [false,true]) test(`uncertain Live release is discarded across a switch, return to A: ${back}`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'}); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready'}); await tick();
  f.input.ctrlButton('left',true);
  f.posts[0].disconnect(); await tick();
  assert.deepEqual(f.posts[1].batch,[{button:'left',down:false}]);
  f.type();
  p.on('B'); if(back) p.on('A');
  f.posts[1].disconnect(); await tick();
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.posts.length,2);
  f.input.padShow({state:'ready'}); f.type();
  assert.deepEqual(f.posts[2].batch,[{key:'x'}]);
  assert.equal(f.posts[2].target,back?'A':'B');
});

for (const waiting of [false,true]) test(`failed release requires a separate explicit recovery, already waiting: ${waiting}`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'}); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready'}); await tick();
  f.input.ctrlKeyEvent(29,true);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  f.input.ctrlSend([{scroll:[0,2]}]);
  f.input.ctrlText('q');
  f.posts[1].truncate(); await tick();
  if (waiting) f.type();
  f.posts[2].disconnect(); await tick();
  assert.equal(f.input.pad.state,'error');
  assert.equal(p.els.padType.disabled,true);
  f.type();
  assert.equal(f.posts.length,3);
  assert.equal(f.input.pad.queue.length,waiting?1:0);
  const retry=p.els.padOn.onclick();
  assert.equal(f.polls.length,0);
  assert.equal(f.posts[3].target,'A');
  assert.deepEqual(f.posts[3].batch,[{key:29,down:false}]);
  f.posts[3].reply({state:'ready',sent:true}); await tick();
  f.polls.shift().reply({state:'ready'}); await retry;
  if (!waiting) f.type();
  assert.deepEqual(f.posts[4].batch,[{key:'x'}]);
  assert.deepEqual(f.input.ctrl.queue,[{text:'q'}]);
  assert.equal(f.posts.length,5);
});

for (const switched of [false,true]) test(`uncertain Live click needs confirmed recovery on the same headset, switch: ${switched}`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'}); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  f.input.ctrlClick('left'); f.input.ctrlText('q'); f.type();
  assert.equal(f.posts.length,1);
  f.posts[0].disconnect(); await tick();
  const up=[{button:'left',down:false}];
  assert.deepEqual(f.posts[1].batch,up);
  f.posts[1].truncate(); await tick();
  f.input.ctrlToggle(true); p.els.padOn.onclick();
  assert.equal(f.posts.length,3);
  assert.deepEqual(f.posts[2].batch,up);
  f.posts[2].reply({sent:false,state:'starting'}); await tick();
  assert.equal(f.polls.length,0);
  assert.equal(f.input.pad.state,'error');
  f.input.ctrlToggle(true);
  assert.deepEqual(f.posts[3].batch,up);
  if (switched) {
    p.on('B');
    assert.equal(f.input.pad.state,'off');
    p.on('A');
  }
  f.posts[3].reply({sent:true,state:'ready'}); await tick();
  assert.equal(f.posts.length,4);
  assert.equal(f.polls.length,switched?0:1);
  if (switched) {
    assert.equal(f.input.pad.queue.length,0);
    assert.equal(f.input.ctrl.queue.length,0);
    assert.equal(f.input.ctrl.on,false);
  } else {
    f.polls.shift().reply({state:'ready',focus:7}); await tick();
    assert.deepEqual(f.posts[4].batch,[{text:'q'}]);
    assert.deepEqual(f.input.pad.queue,[{key:'x'}]);
  }
});

for (const phase of ['late down','lost down','acknowledged up','pad write']) {
  test(`input survives an address edit on the same headset during ${phase}`,async()=>{
    const p=latePage(), f=typingPage(p);
    p.on('A'); f.input.padShow({state:'ready'});
    const pad=phase==='pad write', up=phase==='acknowledged up';
    if (pad) f.type();
    else {
      f.input.ctrlToggle(true);
      const start=f.polls.shift();
      if (up) { start.reply({state:'ready'}); await tick(); }
      f.input.ctrlKeyEvent(29,true);
      if (up) {
        f.posts[0].reply({state:'ready',sent:true}); await tick();
        f.input.ctrlKeyEvent(29,false);
      } else { start.truncate(); await tick(); }
    }
    p.c.connUI.onConnection({...state('A'),route_generation:2});
    f.events.viewerblur();
    f.type();
    assert.equal(f.posts.length,up?2:1);
    if (phase==='lost down') f.posts[0].truncate();
    else f.posts.at(-1).reply({state:'ready',sent:true});
    await tick();
    if (!pad) {
      assert.ok(f.posts[1], 'release must reach the same headset');
      assert.equal(f.posts[1].target,'A');
      assert.deepEqual(f.posts[1].batch,[{key:29,down:false}]);
      if (!up) { f.posts[1].reply({state:'ready',sent:true}); await tick(); }
    }
    assert.equal(f.input.ctrl.sending,false);
    assert.equal(f.posts.length,pad?2:3);
    assert.deepEqual(f.posts.at(-1).batch,[{key:'x'}]);
    f.posts.at(-1).reply({state:'ready',sent:true}); await tick();
    assert.equal(f.input.pad.sending,false);
    assert.equal(f.input.pad.queue.length,0);
  });
}

for (const name of ['copy','undo']) for (const refused of [true,false]) {
  test(`shortcut ${name} stays whole on retry, refused: ${refused}`,async()=>{
    const p=latePage(), f=typingPage(p);
    p.on('A'); f.input.padShow({state:'ready'});
    const codes=[29,name==='copy'?46:44];
    const chord=[...codes.map(keyCode=>({keyCode,down:true})),...codes.reverse().map(keyCode=>({keyCode,down:false}))];
    f.input.padShortcut(name); f.type();
    assert.deepEqual(f.posts[0].batch,chord);
    if (refused) f.posts[0].reply({state:'error',sent:false});
    else f.posts[0].disconnect();
    await tick();
    const retry=p.els.padOn.onclick();
    f.polls.shift().reply({state:'ready'}); await retry;
    assert.deepEqual(f.posts[1].batch, [...(refused?chord:chord.slice(2)),{key:'x'}]);
    f.posts[1].reply({state:'ready',sent:true}); await tick();
    assert.equal(f.posts.length,2);
  });
}

test('lost captured modifier never retries the dependent key as a letter',async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'});
  f.input.padKeyState(29,true); f.input.padKeyState(46,true);
  f.input.padKeyState(46,false); f.input.padKeyState(29,false);
  f.type();
  f.posts[0].disconnect(); await tick();
  const retry=p.els.padOn.onclick();
  f.polls.shift().reply({state:'ready'}); await retry;
  assert.deepEqual(f.posts[1].batch,[{keyCode:46,down:false},{keyCode:29,down:false},{key:'x'}]);
});

test('Live text refused during a handoff waits for an explicit restart',async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  f.input.ctrlText('a'); f.input.ctrlText('b');
  f.posts[0].reply({state:'error',sent:false}); await tick();
  assert.equal(f.input.ctrl.on,false);
  assert.equal(f.posts.length,1);
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  assert.deepEqual(f.posts[1].batch,[{text:'a'},{text:'b'}]);
});

for (const live of [true,false]) test(`split physical chord remembers its modifier, Live: ${live}`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'});
  if (live) {
    f.input.ctrlToggle(true);
    f.polls.shift().reply({state:'ready'}); await tick();
  }
  const key=live?f.input.ctrlKeyEvent:f.input.padKeyState;
  key(29,true); key(46,true); key(46,false); key(29,false);
  assert.equal(f.posts.length,1);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  assert.deepEqual(f.posts[1].batch[0].requires,[29]);
  assert.equal(f.posts[1].batch.at(-1).down,false);
});

for (const status of [200,409]) test(`refused Live modifier retires its queued chord, HTTP ${status}`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  const key=f.input.ctrlKeyEvent;
  key(29,true); key(46,true); key(46,false); key(29,false); f.input.ctrlText('q');
  f.posts[0].reply({state:'error',sent:false,message:'Try again'},status); await tick();
  assert.equal(f.input.ctrl.on,false);
  assert.deepEqual(f.input.ctrl.queue,[{text:'q'}]);
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  assert.deepEqual(f.posts[1].batch,[{text:'q'}]);
});

for (const late of [false,true]) test(`Control off retires a waiting Enter even across keyboard retry, late response: ${late}`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  f.input.ctrlKeyEvent(28,true); f.input.ctrlKeyEvent(28,false); f.input.ctrlText('q');
  if (late) f.input.ctrlToggle(false);
  f.posts[0].reply({state:'waiting',sent:false}); await tick();
  if (!late) f.input.ctrlToggle(false);
  const retry=p.els.padOn.onclick();
  f.polls.shift().reply({state:'ready'}); await retry;
  f.input.ctrl.retryAt=0;
  void f.input.ctrlFlush(); await tick();
  assert.equal(f.posts.length,1);
  assert.deepEqual(f.input.ctrl.queue,[{text:'q'}]);
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  assert.deepEqual(f.posts[1].batch,[{text:'q'}]);
});

for (const restart of [false,true]) test(`Control off during an accepted down sends only the release, restart: ${restart}`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  f.input.ctrlKeyEvent(29,true); f.input.ctrlKeyEvent(46,true); f.input.ctrlText('q');
  f.input.ctrlToggle(false);
  if (restart) {
    f.input.ctrlToggle(true);
    f.polls.shift().reply({state:'ready',focus:7}); await tick();
  }
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  assert.deepEqual(f.posts[1].batch,[{key:29,down:false}]);
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.posts.length,restart?3:2);
  if (restart) assert.deepEqual(f.posts[2].batch,[{text:'q'}]);
  else assert.deepEqual(f.input.ctrl.queue,[{text:'q'}]);
});

test('holding Ctrl through a quick restart cannot turn the next shortcut into a letter',async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready'}); await tick();
  const key=code=>({code,ctrlKey:true,preventDefault(){},stopPropagation(){}});
  f.events.viewerkeydown(key('ControlLeft'));
  f.input.ctrlToggle(false); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready'}); await tick();
  f.events.viewerkeydown(key('KeyC')); f.events.viewerkeyup(key('KeyC'));
  f.events.viewerkeyup(key('ControlLeft'));
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  assert.deepEqual(f.posts.map(r=>r.batch),[[{key:29,down:true}],[{key:29,down:false}]]);
});

function waitingCapture(){
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.padShow({state:'ready'});
  f.events.padAreapointerdown({pointerType:'mouse',button:0});
  f.doc.pointerLockElement=p.els.padArea;
  f.events.docpointerlockchange();
  assert.equal(f.input.pad.captured,true);
  function key(code,down,ctrlKey=false){
    const e={code,ctrlKey,preventDefault(){this.prevented=true;},stopImmediatePropagation(){this.stopped=true;}};
    p.keys[down?'keydown':'keyup'][0](e);
    assert.ok(e.prevented && e.stopped,code);
  }
  key('KeyA',true); key('KeyA',false);
  f.posts[0].reply({state:'waiting',sent:false});
  return {p,f,key};
}

test('captured keys wait in order across the batch limit and Escape releases capture',async()=>{
  const {f,key}=waitingCapture(); await tick();
  assert.equal(f.input.pad.state,'waiting');
  for(let i=0;i<100;i++){key('KeyB',true);key('KeyB',false);}
  key('ControlLeft',true,true); key('KeyC',true,true); key('KeyC',false,true); key('Escape',true,true);
  assert.equal(f.input.pad.captured,false);
  assert.equal(f.doc.pointerLockElement,null);
  assert.equal(f.posts.length,1);
  const pending=f.timers.at(-1)();
  f.polls.shift().reply({state:'ready',queued:1}); await pending;
  assert.equal(f.posts.length,1);
  const poll=f.timers.at(-1)();
  f.polls.shift().reply({state:'ready'}); await poll;
  assert.equal(f.posts[1].count,200);
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.posts[2].count,6);
  const actual=f.posts.slice(1).flatMap(r=>r.batch);
  const pair=code=>[[code,true],[code,false]];
  assert.deepEqual(actual.map(e=>[e.keyCode,e.down]),
    [...pair(30),...Array(100).fill(48).flatMap(pair),[29,true],...pair(46),[29,false]]);
  assert.deepEqual(actual.at(-3).requires,[29]);
  f.posts[2].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.input.pad.queue.length,0);
});

test('captured keys stop on a failed poll and only known unsent presses can retry',async()=>{
  const {p,f,key}=waitingCapture(); await tick();
  key('KeyB',true);
  const poll=f.timers.at(-1)();
  f.polls.shift().truncate(); await poll;
  assert.equal(f.input.pad.captured,false);
  f.events.docpointerlockchange();
  assert.equal(f.input.pad.state,'error');
  assert.match(p.els.padHint.textContent,/Try again/);
  assert.equal(f.posts.length,1);
  const retry=p.els.padOn.onclick();
  f.polls.shift().reply({state:'ready'}); await retry;
  assert.deepEqual(f.posts[1].batch.map(e=>[e.keyCode,e.down]),[[30,true],[30,false],[48,true],[48,false]]);
  f.posts[1].disconnect(); await tick();
  assert.deepEqual(f.input.pad.queue,[{keyCode:30,down:false},{keyCode:48,down:false}]);
});

test('captured keys waiting for queued text cannot follow A-B-A',async()=>{
  const {p,f,key}=waitingCapture(); await tick();
  key('KeyC',true);key('KeyC',false);
  const poll=f.timers.at(-1)();
  p.on('B'); p.on('A');
  f.polls.shift().reply({state:'ready'}); await poll;
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.posts.length,1);
});

for (const outcome of ['cut','toggle','refused','switch']) test(`Live paste keeps every unsent line past 300 waiting chunks: ${outcome}`,async()=>{
  const p=latePage(), f=typingPage(p);
  p.on('A'); f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:7}); await tick();
  const lines=Array.from({length:302},(_,i)=>String(i).padStart(3,'0')+'x'.repeat(96)+'\n');
  f.events.ctrlTypebeforeinput({inputType:'insertFromPaste',data:lines.join(''),preventDefault(){}});
  assert.equal(f.input.ctrl.queue.length,301);
  if (outcome==='toggle') {
    for(let i=0;i<320;i++) f.input.ctrlSend([{scroll:[0,1]}]);
    assert.ok(f.input.ctrl.queue.filter(e=>e.scroll).length<=300);
    f.input.ctrlToggle(false);
    f.input.ctrlToggle(true);
    f.polls.shift().reply({state:'ready',focus:7}); await tick();
  }
  if (outcome==='switch') {p.on('B');p.on('A');}
  const first=f.posts.shift();
  if(outcome==='cut') first.truncate();
  else first.reply(outcome==='refused'?{state:'error',sent:false}:{state:'ready',sent:true});
  await tick();
  if (outcome==='switch') {
    assert.equal(f.posts.length,0);
    assert.equal(f.input.ctrl.queue.length,0);
    return;
  }
  if (outcome!=='toggle') {
    assert.equal(f.posts.length,0);
    f.input.ctrlToggle(true);
    f.polls.shift().reply({state:'ready',focus:7}); await tick();
  }
  const delivered=outcome==='refused'?[]:[first.batch[0].text];
  while(f.posts.length){
    const post=f.posts.shift();
    assert.equal(post.target,'A');
    assert.equal(post.count,1);
    assert.equal(post.batch[0].text,lines[delivered.length]);
    delivered.push(post.batch[0].text);
    post.reply({state:'ready',sent:true}); await tick();
  }
  assert.equal(delivered.length,lines.length);
  assert.deepEqual(delivered,lines);
});

async function livePastePage(original='flat',initial={}){
  const p=latePage(), desk={request:0}, warnings=[];
  let view, panel;
  const f=typingPage(p,null,{getView:()=>view,getDesk:()=>desk,deskPanel:()=>panel},m=>warnings.push(m));
  function show(next=original,window=7,display=':1',extra={}){
    view=next;
    panel={window,display};
    const key=display+'/'+window;
    if(view==='flat')desk.focusRead={request:++desk.request,result:panelFocus(window,display)};
    Object.assign(desk,{loaded:true,error:'',focus:key,shown:view==='flat'?key:null},extra);
    f.input.ctrlShow();
  }
  async function start(status={}){
    f.input.ctrlToggle(true);
    f.polls.shift().reply({state:'ready',...status}); await tick();
  }
  const paste=data=>f.events.ctrlTypebeforeinput({inputType:'insertFromPaste',data,preventDefault(){}});
  p.on('A'); show(); await start(initial);
  paste('a'.repeat(100)+'second line\n');
  assert.equal(f.posts.length,1);
  return {...f,p,show,start,paste,warnings,...p.els};
}

for(const [why,original,destination] of [
  ['cross-view','headset',['flat',7,':1',{focus:':1/8'}]],
  ['different panel','flat',['flat',8]],
  ['different display','flat',['flat',7,':2']],
  ['opposite view','flat',['headset']],
  ['unfocused panel','flat',['flat',7,':1',{focus:':1/8'}]],
  ['stale picture','flat',['flat',7,':1',{shown:':1/8'}]],
  ['unavailable list','flat',['flat',7,':1',{error:'offline'}]],
]) test(`Live paste pauses on ${why} until explicitly resumed at its original destination`,async()=>{
  const f=await livePastePage(original);
  f.input.ctrlToggle(false);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  f.show(...destination); await f.start();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlPending.hidden,false);
  assert.equal(f.ctrlResume.disabled,true);
  assert.equal(f.ctrlDiscard.disabled,false);
  assert.equal(f.ctrlType.disabled,true);
  assert.doesNotMatch(f.ctrlPendingMessage.textContent,/second line/);
  f.ctrlResume.onclick(); f.paste('new text');
  assert.equal(f.posts.length,1);
  f.show(); await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlResume.disabled,false);
  f.ctrlResume.onclick(); await tick();
  assert.deepEqual(f.posts[1].batch,original==='flat'?
    [{text:'second line\n',window:7,display:':1'}]:[{text:'second line\n'}]);
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.ctrlPending.hidden,true);
  assert.equal(f.posts.length,2);
});

for (const restart of [false,true]) test(`Live paste notices a panel change and back during a write, restart: ${restart}`,async()=>{
  const f=await livePastePage();
  if(restart) f.input.ctrlToggle(false);
  f.show('flat',8); f.show();
  if(restart) await f.start();
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlResume.disabled,false);
  f.ctrlDiscard.onclick();
  assert.equal(f.ctrlPending.hidden,true);
  assert.equal(f.ctrlType.disabled,false);
  f.paste('fresh');
  assert.deepEqual(f.posts[1].batch,[{text:'fresh',window:7,display:':1'}]);
});

test('Live paste keeps a refused chunk and cancels new presses while paused',async()=>{
  const f=await livePastePage();
  f.show('flat',8);
  f.posts[0].reply({state:'waiting',sent:false}); await tick();
  f.input.ctrl.retryAt=0;
  f.input.ctrlKeyEvent(29,true); f.input.ctrlKeyEvent(29,false);
  assert.equal(f.posts.length,1);
  assert.match(f.warnings.join(' '),/cancel/i);
  f.show(); f.ctrlResume.onclick();
  assert.equal(f.posts[1].batch[0].text,'a'.repeat(100));
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.posts[2].batch[0].text,'second line\n');
});

test('Live paste ignores old recovery actions and callbacks after A-B-A',async()=>{
  const f=await livePastePage();
  f.show('flat',8);
  const resume=f.ctrlResume.onclick;
  f.p.on('B');f.p.on('A');
  f.posts[0].reply({state:'ready',sent:false}); await tick();
  f.show();await f.start();resume();
  assert.equal(f.ctrlPending.hidden,true);
  assert.equal(f.posts.length,1);
  assert.equal(f.input.ctrl.queue.length,0);
});

test('Live paste sees stale feedback after a quick restart without replaying the attempted chunk',async()=>{
  const f=await livePastePage();
  f.input.ctrlToggle(false); await f.start();
  f.posts[0].reply({state:'ready',sent:true,stale:true,focus:8,display:':1'}); await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlPending.hidden,false);
  assert.equal(f.ctrlResume.disabled,true);
  f.show('flat',8); f.ctrlResume.onclick();
  assert.equal(f.posts.length,1);
  f.show(); f.ctrlResume.onclick();
  assert.deepEqual(f.posts[1].batch,[{text:'second line\n',window:7,display:':1'}]);
});

test('Live paste survives a cut reply and cannot follow new input or a delayed start',async()=>{
  const f=await livePastePage();
  f.posts[0].truncate(); await tick();
  f.input.ctrlToggle(true);
  f.input.ctrlButton('left',true); f.input.ctrlButton('left',false);
  assert.equal(f.posts.length,1);
  f.show('flat',8);
  f.polls.shift().reply({state:'ready'}); await tick();
  assert.equal(f.posts.length,1);
  assert.match(f.warnings.join(' '),/cancel/i);
  f.show(); f.ctrlResume.onclick();
  assert.deepEqual(f.posts[1].batch,[{text:'second line\n',window:7,display:':1'}]);
  f.posts[1].reply({state:'ready',sent:true}); await tick();
  assert.equal(f.posts.length,2);
});

test('Live paste checks the helper focus when restarting from the same Desktop picture',async()=>{
  const f=await livePastePage();
  f.input.ctrlToggle(false);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  f.input.ctrlToggle(true);
  f.polls.shift().reply({state:'ready',focus:8,display:':1'}); await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlResume.disabled,true);
  f.show();f.ctrlResume.onclick();
  assert.deepEqual(f.posts[1].batch,[{text:'second line\n',window:7,display:':1'}]);
});

test('Live paste cannot resume at a different reported Headset focus',async()=>{
  const original={focus:7,display:':1'};
  const f=await livePastePage('headset',original);
  f.input.ctrlToggle(false);
  f.posts[0].reply({state:'ready',sent:true}); await tick();
  await f.start({focus:8,display:':1'});
  assert.equal(f.ctrlResume.disabled,true);
  f.ctrlResume.onclick();
  assert.equal(f.posts.length,1);
  f.input.ctrlToggle(false); await f.start(original);
  assert.equal(f.posts.length,1);
  const checked=f.ctrlResume.onclick();
  f.checks.shift().reply(panelFocus());await checked;
  assert.deepEqual(f.posts[1].batch,[{text:'second line\n',window:7,display:':1'}]);
});

function liveOrderingPage(){
  const p=latePage(), warnings=[];
  const f=typingPage(p,null,{},m=>warnings.push(m));
  const toggle=()=>f.input.ctrlToggle(!f.input.ctrl.on);
  const paste=data=>f.events.ctrlTypebeforeinput({inputType:'insertFromPaste',data,preventDefault(){}});
  const enter=()=>f.events.ctrlKeysclick({target:{closest:s=>s==='[data-ctrl-key]'?{dataset:{ctrlKey:'28'}}:null}});
  const ready=async focus=>{f.polls.shift().reply({state:'ready',focus,display:':1'});await tick();};
  p.on('A');toggle();
  return {...f,p,paste,enter,toggle,ready,warnings,...p.els};
}

for(const poll of [false,true]) test(`connecting Headset paste binds to its own first ready focus, poll: ${poll}`,async()=>{
  const f=liveOrderingPage();
  if(poll){f.polls.shift().reply({state:'starting',focus:8});await tick();}
  f.paste('a'.repeat(100)+'tail\n');
  assert.equal(f.posts.length,0);
  if(poll) void f.timers.at(-1)();
  await f.ready(7);
  assert.deepEqual(f.posts[0].batch,[{text:'a'.repeat(100)}]);
  f.toggle();f.toggle();await f.ready(8);
  f.posts[0].reply({state:'ready',sent:true,focus:7,display:':1'});await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlPending.hidden,false);
  assert.equal(f.ctrlResume.disabled,true);
  f.toggle();f.toggle();await f.ready(7);
  assert.equal(f.posts.length,1);
  const checked=f.ctrlResume.onclick();
  f.checks.shift().reply(panelFocus());await checked;
  assert.deepEqual(f.posts[1].batch,[{text:'tail\n',window:7,display:':1'}]);
});

for(const status of ['late','stale','unknown']) test(`connecting Headset paste cannot adopt the next app after ${status} startup`,async()=>{
  const f=liveOrderingPage(), start=f.polls.shift();
  f.paste('waiting');f.enter();
  if(status!=='late'){
    start.reply({state:'ready',focus:status==='stale'?8:null,stale:status==='stale'});await tick();
  }
  f.toggle();f.toggle();await f.ready(8);
  if(status==='late'){start.reply({state:'ready',focus:7});await tick();}
  assert.equal(f.posts.length,0);
  assert.equal(f.ctrlPending.hidden,false);
  assert.equal(f.ctrlResume.disabled,true);
  assert.equal(f.ctrlDiscard.disabled,false);
  f.ctrlDiscard.onclick();await tick();
  assert.equal(f.posts.length,0);
  f.paste('fresh');
  assert.deepEqual(f.posts[0].batch,[{text:'fresh'}]);
});

for(const action of ['resume','discard','off']) test(`queued Enter is canceled on a Live target change before ${action}`,async()=>{
  const f=await livePastePage();
  f.input.ctrlTap(28);
  f.input.ctrlClick('left');
  f.show('headset');
  f.posts[0].reply({state:'ready',sent:true});await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlPending.hidden,false);
  assert.match(f.warnings.join(' '),/cancel/i);
  f.input.ctrlTap(28); f.input.ctrlClick('right');
  assert.equal(f.posts.length,1);
  if(action==='off'){f.input.ctrlToggle(false);await f.start();}
  if(action==='discard')f.ctrlDiscard.onclick();
  f.show();
  if(action!=='discard'){
    f.ctrlResume.onclick();
    assert.deepEqual(f.posts[1].batch,[{text:'second line\n',window:7,display:':1'}]);
    f.posts[1].reply({state:'ready',sent:true});await tick();
  }
  assert.equal(f.posts.length,action==='discard'?1:2);
});

for(const restart of [false,true]) test(`Live Enter stays after the whole paste on an unchanged target, restart: ${restart}`,async()=>{
  const f=liveOrderingPage();
  await f.ready(7);
  f.paste('a'.repeat(100)+'suffix');
  if(restart){
    f.toggle();
    f.posts[0].reply({state:'ready',sent:true});await tick();
    f.toggle();
  }
  f.paste(' new');f.enter();
  assert.equal(f.posts.length,1);
  if(restart){
    await f.ready(7);
    assert.equal(f.posts.length,1);
    f.checks.shift().reply(panelFocus());await tick();
  } else {f.posts[0].reply({state:'ready',sent:true});await tick();}
  const expected=['suffix',' new'].map(text=>restart?{text,window:7,display:':1'}:{text});
  assert.deepEqual(f.posts[1].batch,expected);
  f.posts[1].reply({state:'ready',sent:true,focus:7,display:':1'});await tick();
  assert.deepEqual(f.posts[2].batch,[{key:28,down:true,window:7,display:':1'},{key:28,down:false}]);
  f.posts[2].reply({state:'ready',sent:true});await tick();
  assert.equal(f.posts.length,3);
});

for(const button of [false,true]) test(`only a required Live release bypasses startup text, button: ${button}`,async()=>{
  const f=liveOrderingPage();
  const hold=down=>button?f.input.ctrlButton('left',down):f.input.ctrlKeyEvent(29,down);
  hold(true);
  f.paste('waiting');f.enter();hold(false);
  f.posts[0].reply({state:'ready',sent:true,focus:7,display:':1'});await tick();
  assert.deepEqual(f.posts[1].batch,[button?{button:'left',down:false}:{key:29,down:false}]);
  f.posts[1].reply({state:'ready',sent:true});await tick();
  assert.equal(f.posts.length,2);
  await f.ready(8);
  assert.equal(f.posts.length,2);
  assert.equal(f.ctrlResume.disabled,true);
});

test('connecting Headset text with null focus needs a positive check before typing',async()=>{
  const f=liveOrderingPage();
  f.paste('check');f.enter();
  await f.ready(null);
  assert.equal(f.posts.length,0);
  f.checks.shift().reply({focus:null,panels:[]});await tick();
  assert.equal(f.posts.length,0);
  assert.equal(f.ctrlResume.disabled,true);
  const recheck=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(nativeFocus(true));await recheck;
  assert.deepEqual(f.posts[0].batch,[{text:'check'}]);
  f.posts[0].reply({state:'ready',focus:null,sent:true});await tick();
  assert.equal(f.posts.length,1);
});

test('a queued tap keeps its own up when a previous hold is released early',async()=>{
  const f=liveOrderingPage();
  f.input.ctrlButton('left',true);
  f.paste('waiting');
  f.input.ctrlButton('left',false);
  f.input.ctrlClick('left');
  f.posts[0].reply({state:'ready',focus:7,sent:true});await tick();
  const up={button:'left',down:false};
  assert.deepEqual(f.posts[1].batch,[up]);
  f.posts[1].reply({state:'ready',sent:true});await tick();
  await f.ready(7);
  assert.deepEqual(f.posts[2].batch,[{text:'waiting'}]);
  f.posts[2].reply({state:'ready',sent:true});await tick();
  assert.deepEqual(f.posts[3].batch,[{button:'left',down:true},up]);
});

test('a paused paste lets through only the release of an acknowledged key',async()=>{
  const f=liveOrderingPage();
  await f.ready(7);
  f.input.ctrlKeyEvent(29,true);
  f.posts[0].reply({state:'ready',focus:7,display:':1',sent:true});await tick();
  f.paste('a'.repeat(100)+'end');f.enter();
  f.posts[1].reply({state:'ready',focus:8,display:':1',sent:true});await tick();
  assert.equal(f.ctrlPending.hidden,false);
  f.events.viewerblur();
  assert.deepEqual(f.posts[2].batch,[{key:29,down:false}]);
  f.posts[2].reply({state:'ready',sent:true});await tick();
  f.ctrlDiscard.onclick();
  assert.equal(f.posts.length,3);
});

test('a stale start cannot override a usable report or authorize recovery',async()=>{
  const f=liveOrderingPage();
  f.input.ctrlKeyEvent(29,true); f.paste('waiting');
  f.posts[0].reply({state:'ready',sent:true,focus:7,display:':1'});await tick();
  f.polls.shift().reply({state:'ready',stale:true,focus:8,display:':1'});await tick();
  assert.equal(f.ctrlResume.disabled,true);
  f.ctrlResume.onclick();
  assert.equal(f.posts.length,1);
  f.events.viewerblur();
  assert.deepEqual(f.posts[1].batch,[{key:29,down:false}]);
  f.posts[1].reply({state:'ready',sent:true,focus:7,display:':1'});await tick();
  const checked=f.ctrlResume.onclick();
  f.checks.shift().reply(panelFocus());await checked;
  assert.deepEqual(f.posts[2].batch,[{text:'waiting',window:7,display:':1'}]);
});

test('Live paste cancellation retires the Enter after a stale last chunk',async()=>{
  const f=liveOrderingPage();await f.ready(7);
  f.paste('message'); f.enter();
  f.posts[0].reply({state:'ready',sent:true,focus:8,display:':1'});await tick();
  assert.equal(f.posts.length,1);
  assert.match(f.warnings.join(' '),/cancel/i);
});

test('queued Enter follows a definitely refused paste on the same app only',async()=>{
  const f=liveOrderingPage();await f.ready(7);
  f.paste('message'); f.enter();
  f.posts[0].reply({state:'waiting',sent:false});await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
  assert.equal(f.posts.length,1);
  f.checks.shift().reply(panelFocus());await tick();
  assert.deepEqual(f.posts[1].batch,[{text:'message',window:7,display:':1'}]);
  f.posts[1].truncate();await tick();
  f.toggle();await f.ready(7);
  assert.equal(f.posts.length,2);
  assert.match(f.warnings.join(' '),/cancel/i);
});

test('a delayed connecting paste cannot follow a real A-B-A switch',async()=>{
  const f=liveOrderingPage(),old=f.polls.shift();
  f.paste('waiting');f.enter();
  f.p.on('B');f.p.on('A');
  f.toggle();await f.ready(7);
  old.reply({state:'ready',focus:7,display:':1'});await tick();
  assert.equal(f.posts.length,0);
  assert.equal(f.input.ctrl.queue.length,0);
  assert.equal(f.ctrlPending.hidden,true);
});

for (const action of ['Enter','click','key']) for (const late of [false,true]) {
  test(`deferred Live ${action} keeps the final text destination, late refusal: ${late}`,async()=>{
    const f=await livePastePage();
    if(action==='Enter') f.input.ctrlTap(28);
    else if(action==='click') f.input.ctrlClick('left');
    else f.input.ctrlTap(30);
    f.posts[0].reply({state:'ready',sent:true}); await tick();
    f.posts[1].reply({state:'ready',sent:true}); await tick();
    assert.equal(f.posts.length,3);
    if(late){f.show('headset');f.show();}
    f.posts[2].reply({state:'waiting',sent:false}); await tick();
    if(!late){f.show('flat',7,':2');f.show();}
    f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
    assert.equal(f.posts.length,3);
    assert.equal(f.input.ctrl.queue.length,0);
    assert.match(f.warnings.join(' '),/cancel/i);
  });
}

for(const status of ['waiting','starting'])test(`deferred Live Enter retries only on an unchanged app after ${status}`,async()=>{
  const f=liveOrderingPage();await f.ready(7);
  f.paste('ok');f.enter();
  f.posts[0].reply({state:'ready',sent:true,focus:7,display:':1'});await tick();
  f.posts[1].reply({state:status,sent:false});await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
  assert.deepEqual(f.posts[2].batch,[{key:28,down:true,window:7,display:':1'},{key:28,down:false}]);
  f.posts[2].reply({state:'ready',sent:true,focus:7,display:':1'});await tick();
  assert.equal(f.posts.length,3);
});

test('deferred Live action stops on conflicting focus in a refusal and keeps the required release',async()=>{
  const f=liveOrderingPage();await f.ready(7);
  f.input.ctrlButton('left',true);
  f.posts[0].reply({state:'ready',sent:true});await tick();
  f.paste('ok');f.enter();f.input.ctrlButton('left',false);
  f.posts[1].reply({state:'ready',sent:true});await tick();
  f.posts[2].reply({state:'waiting',sent:false,focus:8,display:':1'});await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
  assert.deepEqual(f.posts[3].batch,[{button:'left',down:false}]);
  assert.match(f.warnings.join(' '),/cancel/i);
});

for(const failure of ['disconnect','server','error','deadline','poll limit'])test(`failed Live start retires the attempt on ${failure}`,async()=>{
  const f=liveOrderingPage(),start=f.polls.shift();
  f.paste('waiting'); f.enter();
  if(failure==='disconnect')start.disconnect();
  else if(failure==='server')start.reply({error:'offline'},503);
  else if(failure==='error')start.reply({state:'error',message:'offline'});
  else if(failure==='deadline')f.deadlines[0]();
  else {
    start.reply({state:'starting'});await tick();
    for(let n=0;n<30;n++){
      const poll=f.timers.shift()();
      f.polls.shift().reply({state:'starting'});await poll;
    }
  }
  await tick();
  assert.equal(f.input.ctrl.on,false);
  assert.equal(f.input.ctrl.sending,false);
  assert.equal(f.ctrlPending.hidden,false);
  assert.deepEqual(f.input.ctrl.queue,[{text:'waiting'}]);
  assert.match(f.warnings.join(' '),/Control/);
  f.toggle();await f.ready(8);
  if(failure==='deadline'){start.reply({state:'ready',focus:7,display:':1'});await tick();}
  assert.equal(f.posts.length,0);
  f.ctrlDiscard.onclick();f.paste('fresh');
  assert.deepEqual(f.posts[0].batch,[{text:'fresh'}]);
});

async function cachedFocusPage(){
  const f=liveOrderingPage();await f.ready(7);
  f.paste('a'.repeat(100)+'b'.repeat(100)+'tail\n');
  f.toggle();
  f.posts[0].reply({state:'ready',sent:true});await tick();
  f.toggle();await f.ready(8);
  assert.equal(f.ctrlResume.disabled,true);
  return f;
}
function panelFocus(focus=7,display=':1'){
  return {focus_kind:'named',focus,focus_display:display,panels:[{window:focus,display,focused:true}]};
}

test('read-only Headset check recovers all remaining chunks against a cached focus',async()=>{
  const f=await cachedFocusPage();
  for(const reply of [panelFocus(8),panelFocus(7,':2'),{},null,{...panelFocus(),stale:true},
                      {...panelFocus(),panels:[]},{...panelFocus(),error:''}]){
    const checking=f.ctrlCheckFocus.onclick();
    assert.equal(f.checks[0].target,'A');
    f.checks.shift().reply(reply);await checking;
    assert.equal(f.posts.length,1);
    assert.equal(f.ctrlResume.disabled,true);
  }
  const checking=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus());await checking;
  for (const [i,text] of [[1,'b'.repeat(100)],[2,'tail\n']]){
    assert.deepEqual(f.posts[i].batch,[{text,window:7,display:':1'}]);
    f.posts[i].reply({state:'ready',sent:true,focus:8,display:':1'});await tick();
  }
  assert.equal(f.posts.length,3);
  assert.equal(f.input.ctrl.queue.length,0);
});

for(const cancel of ['discard','off','A-B-A','lost reply'])test(`read-only Headset check cannot resume after ${cancel}`,async()=>{
  const f=await cachedFocusPage();
  const checking=f.ctrlCheckFocus.onclick();
  f.ctrlCheckFocus.onclick();
  assert.equal(f.checks.length,1);
  if(cancel==='discard')f.ctrlDiscard.onclick();
  if(cancel==='off'){f.toggle();f.toggle();await f.ready(8);}
  if(cancel==='A-B-A'){f.p.on('B');f.p.on('A');f.toggle();await f.ready(8);}
  if(cancel==='lost reply')f.checks.shift().disconnect();
  else f.checks.shift().reply(panelFocus());
  await checking;await tick();
  assert.equal(f.posts.length,1);
  if(cancel==='lost reply')assert.match(f.ctrlPendingMessage.textContent,/check|try again/i);
});

test('a deferred Enter just after the text response still belongs to the same app',async()=>{
  const f=await livePastePage();
  f.posts[0].reply({state:'ready',sent:true});await tick();
  f.posts[1].reply({state:'ready',sent:true});await tick();
  f.input.ctrlTap(28);
  f.show('headset');f.show();
  f.posts[2].reply({state:'waiting',sent:false});await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
  assert.equal(f.posts.length,3);
  assert.match(f.warnings.join(' '),/cancel/i);
});

test('an older app check cannot win after timeout or a round trip through Desktop',async()=>{
  const f=await livePastePage('headset',{focus:7,display:':1'});
  f.input.ctrlToggle(false);f.posts[0].reply({state:'ready',sent:true});await tick();
  await f.start({focus:8,display:':1'});
  const earlier=f.ctrlCheckFocus.onclick();
  f.show('flat');f.show();
  const later=f.ctrlCheckFocus.onclick();
  assert.equal(f.checks.length,2);
  f.checks[0].reply(panelFocus());await earlier;
  assert.equal(f.posts.length,1);
  f.deadlines.at(-1)();
  f.checks[1].reply(panelFocus());await later;
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlCheckFocus.disabled,false);
  assert.match(f.ctrlPendingMessage.textContent,/try again/i);
});

test('Headset recovery does not guess a missing original display',async()=>{
  const f=await livePastePage('headset',{focus:7});
  f.input.ctrlToggle(false);f.posts[0].reply({state:'ready',sent:true});await tick();
  await f.start({focus:8,display:':1'});
  f.input.ctrlToggle(false);await f.start({focus:7,display:':2'});
  f.ctrlResume.onclick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlResume.disabled,true);
  assert.match(f.ctrlPendingMessage.textContent,/display/i);
  assert.equal(f.ctrlDiscard.disabled,false);
});

test('a failed start with a delayed press releases it but retires queued actions',async()=>{
  const f=liveOrderingPage();
  f.input.ctrlKeyEvent(29,true);
  f.paste('waiting'); f.enter();
  f.polls.shift().disconnect();await tick();
  assert.equal(f.input.ctrl.on,false);
  f.posts[0].reply({state:'ready',sent:true,focus:7,display:':1'});await tick();
  assert.deepEqual(f.posts[1].batch,[{key:29,down:false}]);
  f.posts[1].reply({state:'ready',sent:true});await tick();
  assert.deepEqual(f.input.ctrl.queue,[{text:'waiting'}]);
  assert.equal(f.posts.length,2);
  assert.equal(f.ctrlPending.hidden,false);
});

async function recoveredPaste(revision){
  const f=liveOrderingPage();
  await f.ready(7);
  f.paste('a'.repeat(100)+'tail');
  f.toggle();f.posts[0].reply({state:'ready',sent:true});await tick();
  f.toggle();
  const cached={state:'ready',focus:8,display:':1',...(revision?{focusRevision:revision}:{})};
  f.polls.shift().reply(cached);await tick();
  const resume=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus());await resume;
  const accept=async (status=cached)=>{f.posts.at(-1).reply({...status,sent:true});await tick();};
  await accept();
  assert.equal(f.input.ctrl.queue.length,0);
  return {...f,cached,accept};
}

for(const revision of [null,2]) test(`fresh focus outlives recovered text and intervening clicks, revision: ${revision}`,async()=>{
  const f=await recoveredPaste(revision);
  f.input.ctrlClick('left');await f.accept();await f.accept();
  f.paste('next');f.enter();await f.accept();
  assert.deepEqual(f.posts.at(-1).batch,[{key:28,down:true,window:7,display:':1'},{key:28,down:false}]);
  await f.accept();
  assert.equal(f.warnings.length,0);
  f.paste('b'.repeat(100)+'private tail\n');
  // The recovery check covers only the old paste. This is fresh relative input.
  assert.deepEqual(f.posts.at(-1).batch,[{text:'b'.repeat(100)}]);
  f.toggle();await f.accept();
  const before=f.posts.length;
  f.toggle();f.polls.shift().reply(f.cached);await tick();
  assert.equal(f.posts.length,before);
  assert.equal(f.checks[0].target,'A');
  f.checks.shift().reply(panelFocus(8));await tick();
  assert.equal(f.posts.length,before);
  assert.equal(f.ctrlPending.hidden,false);
  assert.equal(f.ctrlResume.disabled,true);
  const resume=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus());await resume;
  assert.deepEqual(f.posts.at(-1).batch,[{text:'private tail\n',window:7,display:':1'}]);
  await f.accept();
  assert.equal(f.posts.length,before+1);
});

test('fresh focus recognizes a new report even for the previously cached app',async()=>{
  const f=await recoveredPaste(3);
  f.paste('next'); f.enter();
  await f.accept({...f.cached,focusRevision:4});
  assert.equal(f.posts.length,3);
  assert.match(f.warnings.join(' '),/cancel/i);
  f.paste('new');f.enter();await f.accept({...f.cached,focusRevision:4});
  assert.equal(f.posts.at(-1).batch[0].window,8);
});

for(const change of ['same','off','away','A-B-A','failed']) test(`recheck a second interrupted paste before delivery: ${change}`,async()=>{
  const f=await recoveredPaste(2);
  f.paste('b'.repeat(100)+'end');f.toggle();f.toggle();
  f.polls.shift().reply(f.cached);await tick();
  await f.accept();
  assert.equal(f.posts.length,3);
  const check=f.checks.shift();
  assert.equal(check.target,'A');
  if(change==='off')f.toggle();
  if(change==='away'){f.p.on('B');}
  if(change==='A-B-A'){f.p.on('B');f.p.on('A');f.toggle();await f.ready(7);}
  if(change==='failed')check.disconnect();else check.reply(panelFocus());
  await tick();
  if(change==='same'){
    assert.deepEqual(f.posts[3].batch,[{text:'end',window:7,display:':1'}]);
    await f.accept();
  }else assert.equal(f.posts.length,3);
  if(change==='failed'){
    assert.equal(f.ctrlPending.hidden,false);
    f.ctrlDiscard.onclick();
    assert.equal(f.input.ctrl.queue.length,0);
  }
});

test('a definitely refused continuation needs a fresh check before retry',async()=>{
  const f=await recoveredPaste(1);
  f.paste('next');f.enter();
  f.posts.at(-1).reply({state:'waiting',sent:false});await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
  assert.equal(f.posts.length,3);
  f.checks.shift().reply(panelFocus(8));await tick();
  assert.equal(f.posts.length,3);
  assert.equal(f.ctrlPending.hidden,false);
  assert.match(f.warnings.join(' '),/cancel/i);
});

for(const count of [149,150,151,202]) test(`Live key wait preserves ${count} ordered pairs with bounded posts`,async()=>{
  const f=liveOrderingPage();await f.ready(7);
  const key=(code,down,ctrlKey=false)=>{
    const event={code,ctrlKey,preventDefault(){this.prevented=true;},stopPropagation(){this.stopped=true;}};
    f.events[down?'viewerkeydown':'viewerkeyup'](event);
    assert(event.prevented&&event.stopped);
  };
  const expected=[];
  for(let i=0;i<count;i++){
    const code=i<50?'KeyA':'KeyB';
    key(code,true);key(code,false);expected.push([i<50?30:48,true],[i<50?30:48,false]);
    if(i===0 || i%40===39){
      if(i!==0){f.input.ctrl.retryAt=0;void f.input.ctrlFlush();}
      f.posts.shift().reply({state:'waiting',sent:false});await tick();
    }
  }
  if(count===202){
    key('ControlLeft',true,true);
    for(let i=0;i<360;i++)f.input.ctrlSend([{scroll:[1,0]},{dx:1,dy:1}]);
    key('KeyC',true,true);key('KeyC',false,true);key('ControlLeft',false);
    expected.push([29,true],[46,true],[46,false],[29,false]);
    assert.ok(f.input.ctrl.queue.filter(e=>e.scroll||e.dx).length<=300);
  }
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();
  const received=[];
  while(f.posts.length){
    const req=f.posts.shift();
    assert.ok(req.count>0&&req.count<=200);
    for(const e of req.batch)if(e.key){
      received.push([e.key,e.down]);
      if(e.key===46&&e.down)assert.deepEqual(e.requires,[29]);
    }
    req.reply({state:'ready',sent:true,focus:7,display:':1'});await tick();
  }
  assert.equal(received.length,expected.length);
  assert.deepEqual(received,expected);
  assert.equal(f.input.ctrl.keys.size,0);
});

for(const end of ['error','off','switch','changed focus']) test(`Live key wait cannot outlive ${end}`,async()=>{
  const f=liveOrderingPage();await f.ready(7);
  for(let i=0;i<151;i++) f.input.ctrlTap(30);
  f.posts[0].reply({state:'waiting',sent:false});await tick();
  if(end==='off')f.toggle();
  if(end==='switch'){f.p.on('B');f.p.on('A');}
  if(end==='changed focus'||end==='error'){
    f.input.ctrl.retryAt=0;void f.input.ctrlFlush();
    f.posts[1].reply(end==='error'?{state:'error',sent:false}:{state:'waiting',sent:false,focus:8,display:':1'});
    await tick();
  }
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
  assert.equal(f.input.ctrl.queue.length,0);
  assert.equal(f.posts.length,end==='off'||end==='switch'?1:2);
});

test('a new paste during a start with a superseded snapshot uses the new read',async()=>{
  const f=await recoveredPaste(2);
  f.toggle();f.toggle();
  f.paste('new');f.enter();
  f.polls.shift().reply(f.cached);await tick();
  assert.equal(f.posts.length,2);
  assert.equal(f.checks.length,1);
  f.checks.shift().reply(panelFocus());await tick();
  assert.deepEqual(f.posts[2].batch,[{text:'new',window:7,display:':1'}]);
  await f.accept();
  assert.deepEqual(f.posts[3].batch,[{key:28,down:true,window:7,display:':1'},{key:28,down:false}]);
});

test('genuine headset handoff forgets superseded focus, including A-B-A',async()=>{
  const f=await recoveredPaste(2);
  f.p.on('B');f.p.on('A');f.toggle();
  f.polls.shift().reply(f.cached);await tick();
  f.paste('new');f.enter();await f.accept();
  assert.equal(f.checks.length,0);
  assert.equal(f.posts.at(-1).batch[0].window,8);
});

test('Live key wait keeps modifiers across the POST boundary',async()=>{
  const f=liveOrderingPage();await f.ready(7);
  for(let i=0;i<99;i++)f.input.ctrlTap(30);
  f.input.ctrlKeyEvent(29,true);
  f.input.ctrlKeyEvent(46,true);
  f.input.ctrlKeyEvent(46,false);
  f.input.ctrlKeyEvent(29,false);
  f.posts[0].reply({state:'waiting',sent:false});await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
  assert.equal(f.posts[1].batch.length,200);
  assert.deepEqual(f.posts[1].batch.slice(-2).map(e=>[e.key,e.down,e.requires]),[[29,true,undefined],[46,true,[29]]]);
  f.posts[1].reply({state:'ready',sent:true});await tick();
  assert.deepEqual(f.posts[2].batch,[{key:46,down:false},{key:29,down:false}]);
});

test('Live key wait protects the whole backlog during a handoff between batches',async()=>{
  const f=liveOrderingPage();await f.ready(7);
  for(let i=0;i<151;i++)f.input.ctrlTap(30);
  f.posts[0].reply({state:'waiting',sent:false});await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
  f.posts[1].reply({state:'ready',sent:true,focus:8,display:':1'});await tick();
  assert.equal(f.posts.length,2);
  assert.equal(f.input.ctrl.queue.length,0);
  assert.match(f.warnings.join(' '),/cancel/i);
});

test('fresh focus survives a delayed refusal after off and on',async()=>{
  const f=await recoveredPaste(3);
  f.paste('late');f.toggle();f.toggle();
  f.polls.shift().reply(f.cached);await tick();
  f.checks.shift().reply(panelFocus());await tick();
  f.posts[2].reply({...f.cached,sent:false});await tick();
  assert.equal(f.posts.length,3);
  f.checks.shift().reply(panelFocus(8));await tick();
  assert.equal(f.posts.length,3);
  assert.equal(f.ctrlPending.hidden,false);
});

test('fresh focus pins the entire continuation even when a newer report confirms it',async()=>{
  const f=await cachedFocusPage();
  const resume=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus());await resume;
  f.posts[1].reply({state:'ready',sent:true,focus:7,display:':1',focusRevision:5});await tick();
  assert.deepEqual(f.posts[2].batch,[{text:'tail\n',window:7,display:':1'}]);
});

test('a late older focus report cannot undo a newer restart decision',async()=>{
  const f=await recoveredPaste(3);
  f.paste('b'.repeat(100)+'end');f.toggle();f.toggle();
  f.polls.shift().reply({state:'ready',focus:7,display:':1',focusRevision:5});await tick();
  f.posts[2].reply({...f.cached,stale:true,sent:true});await tick();
  assert.equal(f.checks.length,1);
  f.checks.shift().reply(panelFocus());await tick();
  assert.deepEqual(f.posts[3].batch,[{text:'end',window:7,display:':1'}]);
});

test('a change during an automatic continuation check cancels Enter and requires explicit recovery',async()=>{
  const f=await livePastePage('headset',{focus:7,display:':1'});
  f.input.ctrlToggle(false);f.posts[0].reply({state:'ready',sent:true});await tick();
  await f.start({focus:7,display:':1'});
  const read=f.checks.shift();
  f.input.ctrlTap(28);f.show('flat',8);f.show();
  read.reply(panelFocus());await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlPending.hidden,false);
  assert.equal(f.ctrlResume.disabled,true);
  assert.equal(f.ctrlCheckFocus.hidden,false);
  const resume=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus());await resume;
  assert.deepEqual(f.posts[1].batch,[{text:'second line\n',window:7,display:':1'}]);
  f.posts[1].reply({state:'ready',sent:true});await tick();
  assert.equal(f.posts.length,2);
});

async function completedRecovery(){
  const f=await livePastePage('headset',{focus:7,display:':1',focusRevision:1});
  const cached={state:'ready',focus:7,display:':1',focusRevision:1};
  f.input.ctrlToggle(false);
  f.posts[0].reply({...cached,sent:true});await tick();
  await f.start(cached);
  f.checks.shift().reply(panelFocus());await tick();
  f.posts[1].reply({...cached,sent:true});await tick();
  assert.equal(f.input.ctrl.queue.length,0);
  return {...f,cached};
}

for(const late of [false,true])test(`fresh Headset text after Desktop input uses the new app, delayed reply: ${late}`,async()=>{
  const f=await completedRecovery();
  f.show('flat',8);f.paste('desktop');
  assert.deepEqual(f.posts[2].batch,[{text:'desktop',window:8,display:':1'}]);
  if(late)f.show('headset');
  f.posts[2].reply({...f.cached,sent:true});await tick();
  if(!late)f.show('headset');
  f.paste('fresh');f.input.ctrlTap(28);
  assert.deepEqual(f.posts[3].batch,[{text:'fresh'}]);
  f.posts[3].reply({...f.cached,sent:true});await tick();
  assert.deepEqual(f.posts[4].batch,[{key:28,down:true,window:8,display:':1'},{key:28,down:false}]);
  f.posts[4].reply({...f.cached,sent:true});await tick();
  f.paste('a'.repeat(100)+'suffix');
  f.input.ctrlToggle(false);f.posts[5].reply({...f.cached,sent:true});await tick();
  await f.start(f.cached);
  f.checks.shift().reply(panelFocus(7));await tick();
  assert.equal(f.posts.length,6);
  assert.equal(f.ctrlPending.hidden,false);
  const recovery=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus(8));await recovery;
  assert.deepEqual(f.posts[6].batch,[{text:'suffix',window:8,display:':1'}]);
});

test('fresh Headset starts work without Desktop panels after recovery',async()=>{
  const f=await completedRecovery();
  for(let i=0;i<2;i++){
    f.input.ctrlToggle(false);await f.start(f.cached);
    assert.equal(f.checks.length,0,'starting without waiting text needs no panel lookup');
    assert.equal(f.input.ctrl.on,true);
    assert.equal(f.input.ctrl.state,'ready');
    f.input.ctrlSend([{dx:12,dy:0}]);f.input.ctrlClick('left');
    const move=f.posts.at(-1);assert.deepEqual(move.batch,[{dx:12,dy:0}]);
    move.reply({...f.cached,sent:true});await tick();
    const click=f.posts.at(-1);
    assert.deepEqual(click.batch,[{button:'left',down:true},{button:'left',down:false}]);
    click.reply({...f.cached,sent:true});await tick();
    f.paste('native');
    f.checks.shift().reply(nativeFocus());await tick();
    assert.deepEqual(f.posts.at(-1).batch,[{text:'native'}]);
    f.posts.at(-1).reply({...f.cached,sent:true});await tick();
  }
});

test('missing panel never authorizes an interrupted Headset continuation',async()=>{
  const f=await completedRecovery();
  f.paste('x'.repeat(100)+'end');
  f.input.ctrlToggle(false);f.posts[2].reply({...f.cached,sent:true});await tick();
  await f.start(f.cached);
  f.checks.shift().reply({panels:[],focus:null});await tick();
  assert.equal(f.input.ctrl.on,true);
  assert.equal(f.ctrlPending.hidden,false);
  assert.equal(f.ctrlResume.disabled,true);
  assert.equal(f.posts.length,3);
  f.ctrlDiscard.onclick();f.paste('fresh');
  f.checks.shift().reply(nativeFocus());await tick();
  assert.deepEqual(f.posts[3].batch,[{text:'fresh'}]);
});

async function waitingMotion(){
  const f=liveOrderingPage();await f.ready(7);
  f.input.ctrlTap(30);
  f.posts.shift().reply({state:'waiting',sent:false});await tick();
  const flush=()=>{f.input.ctrl.retryAt=0;void f.input.ctrlFlush();return f.posts.shift();};
  return {...f,flush};
}
for(const count of [0,197,198,360])test(`relative motion survives click retry across ${count} scroll events`,async()=>{
  const f=await waitingMotion();
  for(let i=0;i<count;i++)f.input.ctrlSend([{scroll:[0,1]}]);
  f.input.ctrlMoveBy(120,0);f.input.ctrlClick('left');
  for(let i=0;i<3;i++){const post=f.flush();post.reply({state:'waiting',sent:false});await tick();}
  const delivered=[];
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();
  while(f.posts.length){
    const post=f.posts.shift();
    assert.ok(post.count>0 && post.count<=200);
    delivered.push(...post.batch.filter(e=>!e.scroll));
    post.reply({state:'ready',sent:true});await tick();
  }
  assert.deepEqual(delivered.map(e=>[e.key??e.button??e.dx,e.down]),
    [[30,true],[30,false],[120,undefined],['left',true],['left',false]]);
});

test('relative motion preserves drag positions and displacement across queue trimming',async()=>{
  const f=await waitingMotion();
  for(let i=0;i<400;i++)f.input.ctrlSend([{scroll:[1,0]},{dx:10,dy:0}]);
  f.input.ctrlButton('left',true);
  f.input.ctrlMoveBy(30,0);f.input.ctrlButton('left',false);
  f.input.ctrlMoveBy(-20,0);f.input.ctrlClick('right');
  const first=f.flush();first.reply({state:'waiting',sent:false});await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();
  let x=0;const clicks=[];
  while(f.posts.length){
    const post=f.posts.shift();assert.ok(post.count<=200);
    for(const e of post.batch){
      if(e.dx){assert.ok(Math.abs(e.dx)<=2000);x+=e.dx;}
      if(e.button)clicks.push([e.button,e.down,x]);
    }
    post.reply({state:'ready',sent:true});await tick();
  }
  assert.deepEqual(clicks,[['left',true,4000],['left',false,4030],['right',true,4010],['right',false,4010]]);
});

for(const end of ['disconnect','error','switch','off'])test(`relative motion cannot replay or strand a click after ${end}`,async()=>{
  const f=liveOrderingPage();await f.ready(7);
  f.input.ctrlMoveBy(120,0);f.input.ctrlClick('left');
  assert.equal(f.posts.length,1);
  if(end==='switch'){f.p.on('B');f.p.on('A');}
  if(end==='off')f.toggle();
  if(end==='disconnect')f.posts[0].disconnect();else f.posts[0].reply({state:'error',sent:false});
  await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.input.ctrl.queue.length,0);
  if(end==='error'||end==='disconnect')assert.ok(f.warnings.length>0);
});

test('fresh Headset text never reuses a recovered pin after delayed stale feedback',async()=>{
  const f=await completedRecovery();
  f.show('flat',8);f.paste('desktop');
  f.posts[2].reply({...f.cached,sent:true});await tick();
  f.show('headset');
  f.input.ctrlSend([{dx:5,dy:1}]);
  f.posts[3].reply({state:'ready',sent:true,stale:true,focus:8,display:':1',focusRevision:2});await tick();
  f.paste('fresh');
  assert.equal(f.posts.length,4);
  f.checks.shift().reply(nativeFocus());await tick();
  assert.deepEqual(f.posts[4].batch,[{text:'fresh'}]);
  f.posts[4].reply({state:'ready',sent:true,focus:8,display:':1',focusRevision:3});await tick();
  assert.equal(f.posts.length,5);
});

test('relative motion splits a large frame without clipping or reversing the path',async()=>{
  const f=await waitingMotion();
  f.input.ctrlMoveBy(4500,-600);f.input.ctrlClick('left');
  const first=f.flush();
  first.reply({state:'waiting',sent:false});await tick();
  const retry=f.flush();
  const moves=retry.batch.filter(e=>'dx' in e);
  assert.ok(moves.every(e=>e.dx<=2000&&e.dx>0&&e.dy<0));
  assert.equal(moves.reduce((n,e)=>n+e.dx,0),4500);
  assert.equal(moves.reduce((n,e)=>n+e.dy,0),-600);
  assert.equal(retry.batch.at(-2).button,'left');
});

for(const absolute of [false,true])test(`a lost move never repeats movement or a click and still releases an existing hold, absolute: ${absolute}`,async()=>{
  const f=await livePastePage(absolute?'flat':'headset');
  for(let i=0;i<2;i++){f.posts[i].reply({state:'ready',sent:true});await tick();}
  f.input.ctrlButton('left',true);
  f.posts[2].reply({state:'ready',sent:true});await tick();
  if(absolute)f.input.ctrlMoveTo(.1,.5);else f.input.ctrlMoveBy(120,0);
  f.input.ctrlButton('left',false);f.input.ctrlClick('right');
  f.posts[3].disconnect();await tick();
  assert.deepEqual(f.posts[4].batch,[{button:'left',down:false}]);
  f.posts[4].reply({state:'ready',sent:true});await tick();
  await f.start();
  assert.equal(f.posts.length,5);
});

test('relative motion that spans a view change cannot bring a delayed click back',async()=>{
  const f=await livePastePage('headset',{focus:7,display:':1'});
  for(let i=0;i<2;i++){f.posts[i].reply({state:'ready',sent:true});await tick();}
  f.input.ctrlMoveBy(120,0);f.input.ctrlClick('left');
  f.show('flat',8);f.show();
  f.posts[2].reply({state:'waiting',sent:false});await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();await tick();
  assert.equal(f.posts.length,3);
  assert.match(f.warnings.join(' '),/cancel/i);
});

test('a stale response to a separate motion cancels the waiting click',async()=>{
  const f=liveOrderingPage();await f.ready(7);
  f.input.ctrlMoveBy(120,0);f.input.ctrlClick('left');
  f.posts[0].reply({state:'ready',sent:true,stale:true,focus:8,display:':1'});await tick();
  assert.equal(f.posts.length,1);
  assert.match(f.warnings.join(' '),/cancel/i);
});

test('absolute motion keeps drag positions through a refused batch',async()=>{
  const f=await livePastePage();
  for(let i=0;i<2;i++){f.posts.shift().reply({state:'ready',sent:true});await tick();}
  f.input.ctrlTap(30);
  f.posts.shift().reply({state:'waiting',sent:false});await tick();
  f.input.ctrlMoveTo(.2,.3);f.input.ctrlButton('left',true);
  f.input.ctrlMoveTo(.35,.4);f.input.ctrlFlushMoves();
  for(let i=0;i<310;i++)f.input.ctrlSend([{scroll:[0,1]}]);
  f.input.ctrlMoveTo(.45,.5);f.input.ctrlButton('left',false);
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();
  const refused=f.posts.shift();
  refused.reply({state:'waiting',sent:false});await tick();
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();
  const retry=f.posts.shift();
  assert.deepEqual(retry.batch,refused.batch);
  assert.deepEqual(retry.batch.filter(e=>e.fx||e.button).map(e=>e.fx??e.down),[.2,true,.35,.45,false]);
});

test('a changed destination cancels a deferred drag but keeps the original button release',async()=>{
  const f=await livePastePage('headset',{focus:7,display:':1'});
  for(let i=0;i<2;i++){f.posts[i].reply({state:'ready',sent:true});await tick();}
  f.input.ctrlButton('left',true);
  f.posts[2].reply({state:'ready',sent:true});await tick();
  f.input.ctrlMoveBy(120,0);f.input.ctrlButton('left',false);f.input.ctrlClick('right');
  f.posts[3].reply({state:'waiting',sent:false});await tick();
  f.show('flat',8);
  f.input.ctrl.retryAt=0;void f.input.ctrlFlush();
  assert.deepEqual(f.posts[4].batch,[{button:'left',down:false}]);
  assert.match(f.warnings.join(' '),/cancel/i);
});

for(const when of ['before','after','split','drag','large','second refusal']) {
  test(`captured motion and click stay ordered through KDE waiting: ${when}`,async()=>{
    const {f,key}=waitingCapture();
    if(when!=='before')await tick();
    if(when==='split'){
      for(let i=0;i<99;i++){key('KeyB',true);key('KeyB',false);}
    }
    const x=when==='large'?4400:80;
    const move=movementX=>f.events.padAreapointermove({movementX,movementY:0});
    move(x);
    f.events.padAreamousedown({button:0});
    if(when==='drag'){move(45);move(-10);}
    f.events.padAreamouseup({button:0});
    await tick();
    const ready=async()=>{
      const poll=f.timers.at(-1)();f.polls.shift().reply({state:'ready'});await poll;
    };
    await ready();
    f.posts.shift();
    if(when==='second refusal'){
      f.posts.shift().reply({state:'waiting',sent:false});await tick();await ready();
    }
    let at=0;const buttons=[],keys=[],sizes=[],path=[];
    while(f.posts.length){
      const post=f.posts.shift();sizes.push(post.count);
      assert.ok(post.count<=200);
      for(const e of post.batch){
        if('dx' in e){assert.ok(Math.abs(e.dx)<=2000);at+=e.dx;path.push(at);}
        if(e.keyCode)keys.push(e.keyCode);
        if(e.singlehold||e.singlerelease)buttons.push([!!e.singlehold,at]);
      }
      post.reply({state:'ready',sent:true});await tick();
    }
    if(when==='split')assert.deepEqual(sizes,[200,3]);
    if(when==='drag')assert.deepEqual(path,[80,125,115]);
    assert.deepEqual(buttons,[[true,x],[false,when==='drag'?115:x]]);
    assert.deepEqual(keys,[30,30,...Array(when==='split'?198:0).fill(48)]);
  });
}

test('captured motion lost before acknowledgement cancels the click but keeps releases and text',async()=>{
  const p=latePage(),warnings=[],f=typingPage(p,null,{},m=>warnings.push(m));
  p.on('A');f.input.padShow({state:'ready'});
  f.events.padAreapointerdown({pointerType:'mouse',button:0});
  f.doc.pointerLockElement=p.els.padArea;f.events.docpointerlockchange();
  f.events.padAreamousedown({button:0});
  f.posts[0].reply({state:'ready',sent:true});await tick();
  f.events.padAreapointermove({movementX:80,movementY:0});
  f.events.padAreamouseup({button:0});f.events.padAreamousedown({button:2});f.type();
  f.posts[1].disconnect();await tick();
  assert.equal(f.input.pad.state,'error');
  assert.match(warnings.join(' ')+p.els.padHint.textContent,/cancel/i);
  const retry=p.els.padOn.onclick();
  f.polls.shift().reply({state:'ready'});await retry;
  assert.deepEqual(f.posts[2].batch,[{singlerelease:true},{key:'x'}]);
});

test('captured motion and click cannot follow a headset handoff and return',async()=>{
  const {p,f}=waitingCapture();await tick();
  f.events.padAreapointermove({movementX:80,movementY:0});
  f.events.padAreamousedown({button:0});f.events.padAreamouseup({button:0});
  const poll=f.timers.at(-1)();p.on('B');p.on('A');
  f.polls.shift().reply({state:'ready'});await poll;
  assert.equal(f.posts.length,1);
  assert.equal(f.input.pad.queue.length,0);
  assert.equal(f.input.pad.captured,false);
});

async function emptyRestart(){
  const f=await completedRecovery();
  f.input.ctrlToggle(false);await f.start(f.cached);
  assert.equal(f.checks.length,0);
  f.paste('b'.repeat(100)+'second line\n');
  assert.equal(f.posts.length,2);
  assert.equal(f.checks.length,1);
  return f;
}

for(const change of ['same','window','display','missing']){
  test(`second interrupted paste checks the app at entry and recovery: ${change}`,async()=>{
    const f=await emptyRestart();
    f.input.ctrlTap(28);
    f.checks.shift().reply(panelFocus());await tick();
    assert.deepEqual(f.posts[2].batch,[{text:'b'.repeat(100),window:7,display:':1'}]);
    f.input.ctrlToggle(false);
    f.posts[2].reply({...f.cached,sent:true});await tick();
    await f.start(f.cached);
    f.checks.shift().reply(change==='missing'?{focus:null,panels:[]}:
      panelFocus(change==='window'?8:7,change==='display'?':2':':1'));await tick();
    if(change!=='same'){
      assert.equal(f.posts.length,3);
      assert.equal(f.ctrlPending.hidden,false);
      assert.equal(f.ctrlResume.disabled,true);
      const retry=f.ctrlCheckFocus.onclick();f.checks.shift().reply(panelFocus());await retry;
    }
    assert.deepEqual(f.posts[3].batch,[{text:'second line\n',window:7,display:':1'}]);
    f.posts[3].reply({...f.cached,sent:true});await tick();
    assert.equal(f.posts.length,4);
    assert.equal(f.input.ctrl.queue.length,0);
  });
}

for(const end of ['off','A-B-A','failure','timeout','away and back']) {
  test(`second interrupted paste cannot inherit a late entry check after ${end}`,async()=>{
    const f=await emptyRestart(),check=f.checks.shift();
    if(end==='A-B-A'){f.p.on('B');f.p.on('A');}
    if(end==='off'){f.input.ctrlToggle(false);await f.start(f.cached);f.checks.shift().reply(panelFocus(8));await tick();}
    if(end==='timeout')f.deadlines.at(-1)();
    if(end==='away and back'){f.show('flat',8);f.show();}
    if(end==='failure')check.disconnect();else check.reply(panelFocus());
    await tick();
    assert.equal(f.posts.length,2);
    if(end!=='A-B-A'){
      assert.equal(f.ctrlPending.hidden,false);
      f.ctrlDiscard.onclick();
    }
    assert.equal(f.input.ctrl.queue.length,0);
  });
}

test('captured motion for a held button survives Escape before a definite refusal',async()=>{
  const p=latePage(),f=typingPage(p);
  p.on('A');f.input.padShow({state:'ready'});
  f.events.padAreapointerdown({pointerType:'mouse',button:0});
  f.doc.pointerLockElement=p.els.padArea;f.events.docpointerlockchange();
  f.events.padAreamousedown({button:0});
  f.posts.shift().reply({state:'ready',sent:true});await tick();
  f.events.padAreapointermove({movementX:42,movementY:0});
  f.input.padStopCapture();
  f.posts.shift().reply({state:'waiting',sent:false});await tick();
  const poll=f.timers.at(-1)();f.polls.shift().reply({state:'ready'});await poll;
  assert.deepEqual(f.posts[0].batch,[{dx:42,dy:0},{singlerelease:true}]);
});

test('a missing entry reply cannot be confirmed as a native app',async()=>{
  const f=await emptyRestart();
  f.checks.shift().disconnect();await tick();
  assert.equal(f.ctrlResume.disabled,true);
  f.ctrlResume.onclick();await tick();
  assert.equal(f.posts.length,2);
  f.ctrlDiscard.onclick();f.paste('retry');
  assert.equal(f.checks.length,1);
  f.checks.shift().reply(panelFocus(8));await tick();
  assert.deepEqual(f.posts[2].batch,[{text:'retry',window:8,display:':1'}]);
});

test('captured motion at the end of one refused POST stays ahead of the next click',async()=>{
  const {f,key}=waitingCapture();await tick();
  for(let i=0;i<98;i++){key('KeyB',true);key('KeyB',false);}
  key('KeyC',true);
  f.events.padAreapointermove({movementX:80,movementY:0});
  f.events.padAreamousedown({button:0});f.events.padAreamouseup({button:0});
  key('KeyC',false);
  const ready=async()=>{
    const poll=f.timers.at(-1)();f.polls.shift().reply({state:'ready'});await poll;
  };
  await ready();
  assert.equal(f.posts[1].count,200);
  assert.deepEqual(f.posts[1].batch.at(-1),{dx:80,dy:0});
  f.posts[1].reply({state:'waiting',sent:false});await tick();await ready();
  assert.deepEqual(f.posts[2].batch,f.posts[1].batch);
  f.posts[2].reply({state:'ready',sent:true});await tick();
  assert.deepEqual(f.posts[3].batch,[{singlehold:true},{singlerelease:true},{keyCode:46,down:false}]);
});

test('a second interrupted paste in a different app stays with the new window and display',async()=>{
  const f=await emptyRestart();
  f.checks.shift().reply(panelFocus(8,':2'));await tick();
  assert.deepEqual(f.posts[2].batch,[{text:'b'.repeat(100),window:8,display:':2'}]);
  f.input.ctrlToggle(false);f.posts[2].truncate();await tick();
  await f.start(f.cached);
  f.checks.shift().reply(panelFocus());await tick();
  assert.equal(f.posts.length,3);
  assert.equal(f.ctrlResume.disabled,true);
  const resume=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus(8,':2'));await resume;
  assert.deepEqual(f.posts[3].batch,[{text:'second line\n',window:8,display:':2'}]);
});

test('second interrupted paste stays unbound after a native entry and a later named panel',async()=>{
  const f=await emptyRestart();
  f.checks.shift().reply(nativeFocus());await tick();
  assert.deepEqual(f.posts[2].batch,[{text:'b'.repeat(100)}]);
  f.input.ctrlToggle(false);f.posts[2].reply({...f.cached,sent:true});await tick();
  await f.start(f.cached);f.checks.shift().reply(panelFocus(8));await tick();
  f.ctrlResume.onclick();
  assert.equal(f.posts.length,3);
  assert.equal(f.ctrlResume.disabled,true);
  f.ctrlDiscard.onclick();
  assert.equal(f.input.ctrl.queue.length,0);
});

function nativeFocus(background=false){
  return {focus_kind:'native',focus:null,focus_display:null,
    panels:background?[{window:7,display:':1',focused:false}]:[]};
}

async function newHeadsetEntry(during,data='fresh'){
  const f=await completedRecovery();
  f.input.ctrlToggle(false);f.input.ctrlToggle(true);
  if(during)f.paste(data);
  f.polls.shift().reply(f.cached);await tick();
  if(!during){
    assert.equal(f.checks.length,0);
    f.paste(data);
  }
  assert.equal(f.checks.length,1);
  assert.equal(f.posts.length,2);
  return f;
}

for(const during of [false,true])for(const background of [false,true]){
  test(`native foreground allows new Headset text, during start: ${during}, background: ${background}`,async()=>{
    const f=await newHeadsetEntry(during);
    f.checks.shift().reply(nativeFocus(background));await tick();
    assert.deepEqual(f.posts[2].batch,[{text:'fresh'}]);
    f.posts[2].reply({...f.cached,sent:true});await tick();
    assert.equal(f.input.ctrl.queue.length,0);
    assert.equal(f.ctrlPending.hidden,true);
  });
}

for(const during of [false,true])for(const outcome of ['unknown','legacy','http','partial','conflict','stale']){
  test(`inconclusive focus preserves all unsent input for recheck: ${outcome}, during start: ${during}`,async()=>{
    const f=await newHeadsetEntry(during,'b'.repeat(100)+'second line\n');
    const check=f.checks.shift();
    const outcomes={
      unknown:{focus_kind:'unknown',focus:null,panels:[],why:'Use Headset view'},
      legacy:{focus:null,panels:[]},
      partial:{...panelFocus(),focus_kind:'unknown'},
      conflict:{...panelFocus(),focus_kind:'native'},
      stale:{...nativeFocus(true),stale:true},
    };
    if(outcome==='http')check.reply({error:'try later'},502);
    else check.reply(outcomes[outcome]);
    await tick();
    assert.equal(f.posts.length,2);
    assert.equal(f.input.ctrl.queue.length,2);
    assert.equal(f.ctrlPending.hidden,false);
    assert.equal(f.ctrlResume.disabled,true);
    assert.equal(f.ctrlCheckFocus.hidden,false);
    assert.equal(f.ctrlCheckFocus.disabled,false);
    assert.doesNotMatch(f.ctrlPendingMessage.textContent,/second line/);
    const recheck=f.ctrlCheckFocus.onclick();
    f.checks.shift().reply({...panelFocus(),focus_kind:'named'});await recheck;
    assert.deepEqual(f.posts[2].batch,[{text:'b'.repeat(100),window:7,display:':1'}]);
    f.input.ctrlToggle(false);f.posts[2].truncate();await tick();
    await f.start(f.cached);
    f.checks.shift().reply(panelFocus(8));await tick();
    assert.equal(f.posts.length,3);
    const resume=f.ctrlCheckFocus.onclick();
    f.checks.shift().reply(panelFocus());await resume;
    assert.deepEqual(f.posts[3].batch,[{text:'second line\n',window:7,display:':1'}]);
  });
}

test('discard after failed startup lookup requires a new entry check before repaste',async()=>{
  const f=await newHeadsetEntry(true,'lost');
  f.checks.shift().reply({error:'unavailable'},502);await tick();
  f.ctrlDiscard.onclick();
  f.paste('b'.repeat(100)+'second line\n');
  assert.equal(f.posts.length,2);
  assert.equal(f.checks.length,1);
  f.checks.shift().reply(panelFocus(8,':2'));await tick();
  assert.deepEqual(f.posts[2].batch,[{text:'b'.repeat(100),window:8,display:':2'}]);
  f.input.ctrlToggle(false);f.posts[2].reply({...f.cached,sent:true});await tick();
  await f.start(f.cached);f.checks.shift().reply(panelFocus(8,':2'));await tick();
  assert.deepEqual(f.posts[3].batch,[{text:'second line\n',window:8,display:':2'}]);
});

for(const end of ['discard','off','A-B-A','view','timeout']){
  test(`late unsent focus recheck cannot authorize typing after ${end}`,async()=>{
    const f=await newHeadsetEntry(true);
    f.checks.shift().reply({focus_kind:'unknown',focus:null,panels:[]});await tick();
    const pending=f.ctrlCheckFocus.onclick(), reply=f.checks.shift();
    assert.equal(reply.target,'A');
    if(end==='discard')f.ctrlDiscard.onclick();
    if(end==='off')f.input.ctrlToggle(false);
    if(end==='A-B-A'){f.p.on('B');f.p.on('A');}
    if(end==='view'){f.show('flat',8);f.show('headset');}
    if(end==='timeout')f.deadlines.at(-1)();
    reply.reply(panelFocus());await pending;await tick();
    assert.equal(f.posts.length,2);
  });
}

test('an interrupted native suffix cannot use a later unnamed startup as proof',async()=>{
  const f=await newHeadsetEntry(false,'a'.repeat(100)+'suffix');
  f.checks.shift().reply(nativeFocus(true));await tick();
  f.input.ctrlToggle(false);
  f.posts[2].reply({...f.cached,sent:true});await tick();
  await f.start({focus:null,display:null,focusRevision:2});
  assert.equal(f.ctrlResume.disabled,true);
  f.ctrlResume.onclick();f.ctrlCheckFocus.onclick();await tick();
  assert.equal(f.posts.length,3);
  assert.equal(f.ctrlDiscard.disabled,false);
});

test('rechecking wholly unsent input twice cannot send an uncertain chunk again',async()=>{
  const f=await newHeadsetEntry(false,'a'.repeat(100)+'suffix');
  f.checks.shift().reply({focus_kind:'unknown',focus:null,panels:[]});await tick();
  const check=f.ctrlCheckFocus.onclick();
  f.ctrlCheckFocus.onclick();
  assert.equal(f.checks.length,1);
  f.checks.shift().reply(panelFocus());await check;
  f.posts[2].disconnect();await tick();
  await f.start(f.cached);
  f.checks.shift().reply(panelFocus());await tick();
  assert.deepEqual(f.posts.map(r=>r.batch[0].text.length),[100,12,100,6]);
  assert.deepEqual(f.posts[3].batch,[{text:'suffix',window:7,display:':1'}]);
});

test('a new app report during an entry check cannot authorize or retarget waiting text',async()=>{
  const f=await newHeadsetEntry(true);
  const check=f.checks.shift();
  assert.equal(f.input.ctrl.state,'ready');
  const poll=f.input.ctrlPoll(1);
  f.polls.shift().reply({state:'ready',focus:8,display:':1',focusRevision:2});await tick();
  check.reply(panelFocus());await tick();
  assert.equal(f.posts.length,2,'an older read cannot start a POST');
  await poll;
  assert.equal(f.posts.length,2);
  assert.equal(f.ctrlPending.hidden,false);
});

test('legacy focus needs an unambiguous focused panel and a valid display',async()=>{
  const f=await newHeadsetEntry(false);
  f.checks.shift().reply({focus:null,focus_display:null,panels:[],why:'Use Headset view'});await tick();
  const ambiguous=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply({focus:7,focus_display:':1',panels:[
    {window:7,display:':1',focused:true},{window:8,display:':1',focused:true}
  ]});await ambiguous;
  assert.equal(f.posts.length,2);
  for(const display of [null,'','invalid',':1']){
    const pending=f.ctrlCheckFocus.onclick();
    f.checks.shift().reply({focus:7,focus_display:display,panels:[{window:7,display,focused:true}]});
    await pending;
    assert.equal(f.posts.length,display===':1'?3:2);
  }
  assert.deepEqual(f.posts[2].batch,[{text:'fresh',window:7,display:':1'}]);
});

test('a named suffix cannot use a native foreground with its original panel in the background',async()=>{
  const f=await emptyRestart();
  f.checks.shift().reply(panelFocus());await tick();
  f.input.ctrlToggle(false);f.posts[2].reply({...f.cached,sent:true});await tick();
  await f.start(f.cached);
  f.checks.shift().reply(nativeFocus(true));await tick();
  assert.equal(f.posts.length,3);
  assert.equal(f.ctrlResume.disabled,true);
  const recheck=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(nativeFocus(false));await recheck;
  assert.equal(f.posts.length,3);
  const resume=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus());await resume;
  assert.deepEqual(f.posts[3].batch,[{text:'second line\n',window:7,display:':1'}]);
});

// test_touch.py supplies frame_touch.panels() output from simulated X displays.
if(process.env.FRAME_TEST_PANEL_JSON){
  const {desktop={},...results}=JSON.parse(process.env.FRAME_TEST_PANEL_JSON);
  for(const [name,result] of Object.entries(desktop)){
    test(`panel JSON keeps Desktop capture available: ${name}`,async()=>{
      const requests=[];
      const cap=require('../ui/capture-ui.js').mount({
        bind:false,startPolling:false,api:async()=>result,
        Image:class{set src(url){this.onload()}},
        fetch:async url=>{
          requests.push(url);
          return new Response('image',{headers:{'X-Capture-Source':'panel'}});
        }
      });
      cap.view='flat';
      await cap.loadPanels();
      assert.equal(await cap.capture(),true);
      assert.equal(cap.desk.shown,':1/7');
      assert.deepEqual(requests,['/api/screenshot?view=panel&window=7&display=%3A1']);
    });
  }
  for(const during of [true,false]) for(const [name,result] of Object.entries(results)){
    test(`panel JSON gates fresh text: ${name}, during start: ${during}`,async()=>{
      const f=await newHeadsetEntry(during,'b'.repeat(100)+'second line\n');
      f.checks.shift().reply(result);await tick();
      const native=name==='absent'||name==='background';
      if(name!=='visible' && !native){
        assert.equal(f.posts.length,2);
        assert.equal(f.input.ctrl.queue.length,2);
        assert.equal(f.ctrlCheckFocus.disabled,false);
        assert.equal(f.ctrlCheckFocus.hidden,false);
        const checking=f.ctrlCheckFocus.onclick();
        f.checks.shift().reply(results.visible);await checking;
      }
      const target=native?{}:{window:7,display:':1'};
      for(const [index,text] of [[2,'b'.repeat(100)],[3,'second line\n']]){
        assert.deepEqual(f.posts[index].batch,[{text,...target}]);
        f.posts[index].reply({...f.cached,sent:true});await tick();
      }
      assert.equal(f.posts.length,4);
      assert.equal(f.input.ctrl.queue.length,0);
    });
  }
}

const staleReady={state:'ready',focus:8,display:':1',stale:true,focusRevision:2};
async function staleEntry(during){
  const f=liveOrderingPage();
  const paste=()=>f.paste('a'.repeat(100)+'second line\n');
  if(during)paste();
  f.polls.shift().reply(staleReady);await tick();
  if(!during){
    assert.equal(f.checks.length,0,'stale startup alone still permits pointer use');
    paste();
  }
  assert.equal(f.posts.length,0);
  assert.equal(f.checks.length,1);
  assert.equal(f.checks[0].target,'A');
  return f;
}
for(const during of [false,true])for(const kind of ['named','native','unknown']){
  test(`stale Live startup checks ${kind} before typing, during: ${during}`,async()=>{
    const f=await staleEntry(during);
    f.checks.shift().reply(kind==='native'?nativeFocus(true):kind==='named'?panelFocus():
      {focus_kind:'unknown',focus:null,panels:[]});await tick();
    if(kind==='unknown'){
      assert.equal(f.posts.length,0);
      assert.equal(f.ctrlCheckFocus.disabled,false);
      const retry=f.ctrlCheckFocus.onclick();
      f.checks.shift().reply(panelFocus());await retry;
    }
    const target=kind==='native'?{}:{window:7,display:':1'};
    assert.deepEqual(f.posts[0].batch,[{text:'a'.repeat(100),...target}]);
    f.posts[0].reply({...staleReady,sent:true});await tick();
    assert.deepEqual(f.posts[1].batch,[{text:'second line\n',...target}]);
    f.posts[1].reply({state:'ready',sent:true,focus:kind==='native'?null:7,display:':1',focusRevision:3});await tick();
    assert.equal(f.input.ctrl.queue.length,0);
    assert.equal(f.ctrlPending.hidden,true);
    assert.equal(f.posts.length,2);
  });
}

for(const delivery of ['accepted','uncertain','refused'])test(`stale Live startup retains only unsent text on restart: ${delivery}`,async()=>{
  const f=await staleEntry(true);
  f.checks.shift().reply(panelFocus());await tick();
  f.toggle();
  if(delivery==='uncertain')f.posts[0].disconnect();
  else f.posts[0].reply({...staleReady,sent:delivery==='accepted'});
  await tick();
  f.toggle();f.polls.shift().reply(staleReady);await tick();
  f.checks.shift().reply(panelFocus(8));await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlResume.disabled,true);
  const retry=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus());await retry;
  const remaining=delivery==='refused'?['a'.repeat(100),'second line\n']:['second line\n'];
  for(const [i,text] of remaining.entries()){
    assert.deepEqual(f.posts[i+1].batch,[{window:7,display:':1',text}]);
    f.posts[i+1].reply({state:'ready',focus:7,display:':1',sent:true,focusRevision:3});await tick();
  }
  assert.equal(f.posts.length,1+remaining.length);
});

test('stale Live startup never uses the old check after A-B-A',async()=>{
  const f=await staleEntry(false);
  const check=f.checks.shift();
  f.p.on('B');f.p.on('A');f.toggle();await f.ready(7);
  check.reply(panelFocus());await tick();
  assert.equal(f.posts.length,0);
  assert.equal(f.input.ctrl.queue.length,0);
});

test('stale Live startup still checks a fresh paste after a repeated pointer report',async()=>{
  const f=liveOrderingPage();
  f.polls.shift().reply(staleReady);await tick();
  f.input.ctrlMoveBy(20,0);f.input.ctrlFlushMoves();
  f.posts[0].reply({...staleReady,sent:true});await tick();
  f.paste('fresh');
  assert.equal(f.posts.length,1);
  assert.equal(f.checks.length,1);
  f.checks.shift().reply(panelFocus());await tick();
  assert.deepEqual(f.posts[1].batch,[{window:7,display:':1',text:'fresh'}]);
});

for(const focus of [7,8])test(`stale Live startup clears on the first write with focus ${focus}`,async()=>{
  const f=await staleEntry(false);
  f.checks.shift().reply(panelFocus());await tick();
  f.posts[0].reply({state:'ready',sent:true,focus,display:':1',focusRevision:3});await tick();
  if(focus===8){
    assert.equal(f.posts.length,1);
    assert.equal(f.ctrlResume.disabled,true);
    const retry=f.ctrlCheckFocus.onclick();
    f.checks.shift().reply(panelFocus());await retry;
  }
  assert.deepEqual(f.posts[1].batch,[{window:7,display:':1',text:'second line\n'}]);
});

async function staleDesktopEntry(){
  const p=latePage(),desk={loaded:true,shown:null,focus:':1/7'};
  let view='flat';
  const f=typingPage(p,null,{getView:()=>view,getDesk:()=>desk,deskPanel:()=>({window:7,display:':1'})});
  p.on('A');f.input.ctrlToggle(true);
  f.polls.shift().reply(staleReady);await tick();
  view='headset';f.input.ctrlShow();
  assert.equal(f.checks.length,0);
  f.input.ctrlText('a'.repeat(100)+'second line\n');
  assert.equal(f.posts.length,0);
  assert.equal(f.checks.length,1);
  return {...f,p,...p.els};
}

for(const origin of ['Desktop','discard'])test(`fresh paste checks stale focus after ${origin}`,async()=>{
  let f;
  if(origin==='Desktop')f=await staleDesktopEntry();
  else{
    f=await staleEntry(true);
    const old=f.checks.shift();
    await f.toggle();f.toggle();f.polls.shift().reply(staleReady);await tick();
    f.ctrlDiscard.onclick();
    f.paste('a'.repeat(100)+'second line\n');
    old.reply(panelFocus(8));await tick();
    assert.equal(f.posts.length,0);
    assert.equal(f.checks.length,1);
  }
  const request=f.checks.shift();
  assert.equal(request.target,'A');
  request.reply(panelFocus());await tick();
  assert.deepEqual(f.posts[0].batch,[{window:7,display:':1',text:'a'.repeat(100)}]);
  f.posts[0].reply({...staleReady,sent:true});await tick();
  assert.deepEqual(f.posts[1].batch,[{window:7,display:':1',text:'second line\n'}]);
  f.posts[1].reply({state:'ready',sent:true,focus:7,display:':1',focusRevision:3});await tick();
  assert.equal(f.input.ctrl.queue.length,0);
  assert.equal(f.posts.length,2);
});

test('stale Desktop entry never types after a headset switch during the check',async()=>{
  const f=await staleDesktopEntry();
  const old=f.checks.shift();
  f.p.on('B');f.p.on('A');
  old.reply(panelFocus());await tick();
  assert.equal(f.posts.length,0);
  assert.equal(f.input.ctrl.queue.length,0);
});

test('stale Desktop entry cannot send an uncertain chunk or its suffix to a different display',async()=>{
  const f=await staleDesktopEntry();
  f.checks.shift().reply(panelFocus());await tick();
  f.posts[0].disconnect();await tick();
  f.input.ctrlToggle(true);f.polls.shift().reply(staleReady);await tick();
  f.checks.shift().reply(panelFocus(7,':0'));await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlResume.disabled,true);
  const retry=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus());await retry;
  assert.deepEqual(f.posts[1].batch,[{window:7,display:':1',text:'second line\n'}]);
});

test('a stale clear with no observed app cannot authorize a fresh paste',async()=>{
  const f=liveOrderingPage();await f.ready(7);
  f.input.ctrlSend([{dx:1,dy:0}]);
  f.posts[0].reply({state:'ready',sent:true,focus:null,display:null,focusRevision:2});await tick();
  f.paste('fresh');
  assert.equal(f.posts.length,1);
  f.checks.shift().reply(panelFocus(7,':0'));await tick();
  assert.deepEqual(f.posts[1].batch,[{window:7,display:':0',text:'fresh'}]);
});

// Keep the same Desktop picture and list objects across renders and Control starts.
function focusPage(){
  const p=latePage(),win=p.c.window;
  const cap=require('../ui/capture-ui.js').mount({
    bind:false,startPolling:false,window:win,api:(...args)=>p.c.api(...args),
    hooks:{ctrlShow:()=>f.input.ctrlShow()},
    Image:class{set src(url){this.onload()}},
    fetch:async url=>new Response('image',{headers:{'X-Capture-Source':url.includes('panel')?'panel':'steamvr'}})
  });
  const f=typingPage(p,null,{getView:()=>cap.view,getDesk:()=>cap.desk,deskPanel:cap.deskPanel});
  p.on('A');
  const show=async view=>{cap.view=view;f.input.ctrlShow();assert.equal(await cap.capture(),true);};
  const list=async (id=7,display=':0')=>{
    const read=cap.loadPanels();f.checks.shift().reply(panelFocus(id,display));await read;
  };
  const toggle=()=>f.input.ctrlToggle(!f.input.ctrl.on);
  const ready=async report=>{f.polls.shift().reply(report);await tick();};
  const type=()=>{for(const data of 'review')f.events.ctrlTypebeforeinput({inputType:'insertText',data,preventDefault(){}});};
  return {...f,...p.els,cap,p,show,list,toggle,ready,type};
}

const focusOnOne={state:'ready',focus:7,display:':1',focusRevision:1};
for(const order of ['restart','redraw','late list','different ID'])test(`cached Desktop never authorizes a Headset suffix: ${order}`,async()=>{
  const f=focusPage(),report={...focusOnOne,focus:order==='different ID'?8:7};
  await f.list();await f.show('flat');
  const late=order==='late list'&&f.cap.loadPanels();
  f.toggle();await f.ready(report);
  if(late){f.checks.shift().reply(panelFocus(7,':0'));await late;}
  if(order==='redraw'){await f.show('headset');await f.show('flat');}
  else{await f.toggle();f.toggle();await f.ready(report);}
  await f.show('headset');
  f.input.ctrlText('a'.repeat(100)+'second line\n');
  assert.equal(f.posts.length,0);
  f.checks.shift().reply(panelFocus(report.focus));await tick();
  assert.deepEqual(f.posts[0].batch,[{window:report.focus,display:':1',text:'a'.repeat(100)}]);
  const off=f.toggle();
  f.posts[0].reply({...report,sent:true});await off;
  f.toggle();await f.ready(report);
  f.checks.shift().reply(panelFocus(7,':0'));await tick();
  assert.equal(f.posts.length,1);
  assert.equal(f.ctrlResume.disabled,true);
  const resume=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(panelFocus(report.focus));await resume;
  assert.deepEqual(f.posts[1].batch,[{window:report.focus,display:':1',text:'second line\n'}]);
});

test('a newer Desktop list supersedes a repeated helper snapshot exactly once',async()=>{
  const f=focusPage();
  f.toggle();await f.ready(focusOnOne);
  await f.list();await f.show('flat');await f.show('headset');
  f.input.ctrlText('new');f.input.ctrlTap(28);
  f.posts[0].reply({...focusOnOne,sent:true});await tick();
  assert.deepEqual(f.posts[1].batch,[{key:28,down:true,window:7,display:':0'},{key:28,down:false}]);
  f.posts[1].reply({...focusOnOne,sent:true,focusRevision:2});await tick();
  await f.show('flat');await f.show('headset');f.type();
  assert.equal(f.posts.length,2);
  f.checks.shift().reply(panelFocus());await tick();
  assert.equal(f.posts[2].batch.map(e=>e.text).join(''),'review');
  assert.ok(f.posts[2].batch.every(e=>e.display===':1'));
});

async function unsentStartup(reason){
  const f=focusPage();
  if(reason==='cached'){
    await f.list(7,':1');await f.show('flat');
    f.toggle();await f.ready(focusOnOne);await f.toggle();
  }
  f.toggle();await f.show('headset');f.type();
  const start=f.polls.shift();
  if(reason==='stale'){
    await f.list(7,':1');await f.show('flat');
    start.reply(staleReady);await tick();await f.show('headset');
  }else if(reason==='cached'){
    start.reply(focusOnOne);await tick();
    assert.equal(f.checks.length,1);
    f.checks.shift().reply({focus_kind:'unknown',panels:[]});await tick();
  }else{
    if(reason==='disconnect')start.disconnect();
    else if(reason==='late')await f.toggle();
    else f.deadlines[0]();
    await tick();f.toggle();await f.ready(focusOnOne);
    if(reason!=='disconnect'){start.reply({...focusOnOne,display:':0'});await tick();}
  }
  assert.equal(f.posts.length,0);
  assert.equal(f.input.ctrl.queue.map(e=>e.text).join(''),'review');
  assert.equal(f.ctrlCheckFocus.hidden,false);
  assert.equal(f.ctrlCheckFocus.disabled,false);
  assert.equal(f.ctrlResume.disabled,true);
  return f;
}

for(const reason of ['stale','disconnect','late','timeout','cached'])test(`wholly unsent startup text can be checked after ${reason}`,async()=>{
  const f=await unsentStartup(reason);
  const check=f.ctrlCheckFocus.onclick();
  assert.equal(f.checks[0].target,'A');
  f.checks.shift().reply(panelFocus());await check;
  assert.equal(f.posts.length,1);
  assert.equal(f.posts[0].batch.map(e=>e.text).join(''),'review');
  assert.ok(f.posts[0].batch.every(e=>e.window===7&&e.display===':1'));
  f.posts[0].reply({...focusOnOne,sent:true});await tick();
  assert.equal(f.input.ctrl.queue.length,0);
});

for(const end of ['off','view','A-B-A','discard'])test(`wholly unsent startup check retires on ${end}`,async()=>{
  const f=await unsentStartup('disconnect');
  const check=f.ctrlCheckFocus.onclick(),old=f.checks.shift();
  if(end==='off'){await f.toggle();f.toggle();await f.ready(focusOnOne);}
  if(end==='view'){await f.list();await f.show('flat');await f.show('headset');}
  if(end==='A-B-A'){f.p.on('B');f.p.on('A');}
  if(end==='discard')f.ctrlDiscard.onclick();
  old.reply(panelFocus());await check;await tick();
  assert.equal(f.posts.length,0);
});

test('a newer helper confirmation cannot revive a conflict with an old picture',async()=>{
  const f=focusPage();await f.list();await f.show('flat');
  f.toggle();await f.ready(focusOnOne);await f.show('headset');
  f.input.ctrlText('a'.repeat(100)+'end');
  f.checks.shift().reply(panelFocus());await tick();
  f.posts[0].reply({...focusOnOne,focusRevision:2,sent:true});await tick();
  assert.deepEqual(f.posts[1].batch,[{window:7,display:':1',text:'end'}]);
});

test('a first Desktop list already in flight at startup cannot supply Headset focus',async()=>{
  const f=focusPage();
  const list=f.cap.loadPanels();
  f.toggle();await f.ready(focusOnOne);
  f.checks.shift().reply(panelFocus(7,':0'));await list;
  await f.show('flat');await f.show('headset');f.type();
  assert.equal(f.posts.length,0);
  f.checks.shift().reply(panelFocus());await tick();
  assert.equal(f.posts[0].batch[0].display,':1');
});

test('a captured panel with incomplete focus evidence cannot authorize Headset text',async()=>{
  const f=focusPage();
  f.toggle();await f.ready(focusOnOne);
  const list=f.cap.loadPanels();
  f.checks.shift().reply({...panelFocus(7,':0'),focus_kind:'unknown'});await list;
  await f.show('flat');await f.show('headset');f.type();
  assert.equal(f.posts.length,0);
  f.checks.shift().reply({focus_kind:'unknown',panels:[]});await tick();
  assert.equal(f.posts.length,0);
  assert.equal(f.ctrlCheckFocus.disabled,false);
});

for(const native of [false,true])test(`an attempted startup paste cannot rebind its remaining text, native: ${native}`,async()=>{
  const f=focusPage();f.toggle();f.input.ctrlText('a'.repeat(100)+'end');
  f.polls.shift().disconnect();await tick();f.toggle();await f.ready(focusOnOne);
  const check=f.ctrlCheckFocus.onclick();
  f.checks.shift().reply(native?nativeFocus(true):panelFocus());await check;
  assert.equal(f.posts[0].batch[0].text,'a'.repeat(100));
  f.posts[0].disconnect();await tick();f.toggle();await f.ready(focusOnOne);
  f.checks.shift().reply(panelFocus(7,':0'));await tick();
  assert.equal(f.posts.length,1);
  assert.deepEqual(f.input.ctrl.queue,[{text:'end'}]);
  assert.equal(f.ctrlResume.disabled,true);
  if(native)assert.equal(f.ctrlCheckFocus.hidden,true);
  else{
    const resume=f.ctrlCheckFocus.onclick();
    f.checks.shift().reply(panelFocus());await resume;
    assert.deepEqual(f.posts[1].batch,[{window:7,display:':1',text:'end'}]);
  }
});
