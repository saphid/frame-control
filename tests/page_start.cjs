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
    assert.deepEqual(seen, wait ? ['dropStoreLists', 'ctrlReset', 'resetShots', 'forgetHeadsetTools', 'readHeadsetTool'] : [], title + ': once, and nothing typed');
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
  p.c.fetch = async (path, opts) => path !== '/api/telemetry' ? fetch(path, opts) : ({ ok: true, json: async () => opts.body ? { diagnostics: true, sent: [], id: 'user' }
    : new Promise(done => { release = done; }) });
  const loading = p.c.loadTelemetry();
  await tick();
  p.on('B');
  await p.c.setTelemetry({ diagnostics: true });
  assert.equal(p.els.tDiag.checked, true);
  release({ diagnostics: false, sent: [], id: 'user' });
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
    return { diagnostics: saved, sent: [], id: 'user' };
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
  p.c.api = (path, body) => new Promise(resolve => waiting.push(() => resolve({ sent: [], id: 'user', ...body })));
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
    replies.push(() => resolve({ sent: [], id: 'user', ...body }));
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
