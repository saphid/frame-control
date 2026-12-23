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

// Every address the page asks, by whose it is. A new one belongs in one of these lists.
const COMPUTERS = `android/reports apk-versions connection connection/events contact contact/prompt decky/store devices devices/ extensions host host/steam-libraries host/wireless
  host/wireless-traffic job job/cancel licenses power power/report queue report search settings/artwork setup/discover setup/pair-devkit setup/status
  steam-pipewire steam/browse steam/details steam/reports steam/search telemetry telemetry/event titles/job voice webinstall/cancel webinstall/job`.split(/\s+/);
const HEADSETS = `android android/display android/displays artwork/custom artwork/custom/image audio-routes charge-history clipboard clips clips/export comfort
  decky decky/plugin flatpak headset headset/calls headset/glance headset/phone-screen imported input input/focus launch launcher media mods open panels phone report/preview running screenshot
  shots shots/image shots/save sources/install status steam steam/owned storage stream titles touch tracking transfer travel upload volume vr vr/utilities
  webinstall/check webinstall/start`.split(/\s+/);
// Reading these is about this computer, and so are the first changes. The second ones are for the headset.
const BOTH = {
  'android/backup': ['discard', 'begin inspect install'], autosync: ['settings', 'now resume'],
  backup: ['list verify open', 'backup restore plan preview session gamemode desktop-preview desktop-revert'], macview: ['permissions', 'enable show stop'],
  meta: ['connect disconnect cancel-signin', 'install test'], nxnative: ['add refresh remove', 'install'], quest: ['', 'import'], record: ['', 'start stop'],
  sources: ['enable add remove set-token clear-token', 'game-data'], 'sources/details': ['', '']
};
const words = list => list.split(' ').filter(Boolean);

test('every request is known as this computer\'s or the headset\'s', () => {
  const used = new Set();
  for (const file of fs.readdirSync(ui).filter(name => /\.js$|^index\.html$/.test(name)))
    for (const [, name] of fs.readFileSync(path.join(ui, file), 'utf8').matchAll(/["'`}]\/api\/([\w/-]+)/g)) used.add(name);
  assert.deepEqual([...used].sort(), [...COMPUTERS, ...HEADSETS, ...Object.keys(BOTH)].sort());
});

test('what is about this computer goes out at once and a switch takes no answer away; the rest is for one headset', async () => {
  const mine = [], theirs = [];
  for (const name of COMPUTERS) mine.push([name], [name, {}]);
  for (const name of HEADSETS) theirs.push([name], [name, {}]);
  for (const [name, [own, other]] of Object.entries(BOTH)) {
    mine.push([name], [name + '?a=1'], ...words(own).map(action => [name, { action }]));
    theirs.push([name, {}], ...words(other).map(action => [name, { action }]));
  }
  for (const [list, kept] of [[mine, true], [theirs, false]]) for (const [name, body] of list) {
    const p = page(), what = name + ' ' + JSON.stringify(body), url = '/api/' + name;
    p.c.fetch = async asked => { p.asked ||= asked === url; return { ok: true, json: async () => ({ url: asked, devices: [], networks: [] }) }; };
    p.c.api(url, body);
    await tick();
    assert.equal(!!p.asked, kept, what + ' before the page knows its headset');
    p.on('A');
    await tick();
    const answer = p.c.api(url, body).then(r => r.url, e => e.message);
    p.on('B');
    assert.equal(await answer, kept ? url : 'Switched headsets', what);
  }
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
    for (const name of ['forgetHeadsetTools', 'readHeadsetTool', 'padReset', 'ctrlReset', 'clearStoreOnSwitch', 'dropStoreLists', 'forgetFocus', 'resetShots']) p.hooks[name] = () => seen.push(name);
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
    assert.deepEqual(seen, wait ? ['dropStoreLists', 'forgetFocus', 'resetShots', 'forgetHeadsetTools', 'readHeadsetTool'] : [], title + ': once, and nothing typed');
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

test('the Quest and Meta lists say what is on the headset in use', async () => {
  const els = {}, $ = id => els[id] ??= { innerHTML: '', textContent: '', value: '', style: {}, classList: { toggle() {}, add() {}, remove() {} }, setAttribute() {}, querySelectorAll: () => [] };
  const answers = { '/api/quest': { quest: { serial: 'Q' }, apps: [{ package: 'org.example.game', apks: [] }] }, '/api/meta': { connected: true },
    '/api/meta?library=1': { connected: true, apps: [{ id: '1', name: 'Game', package: 'org.example.game' }] }, '/api/android': { apps: [{ package: 'org.example.game' }] } };
  const installing = new Set(), store = StoreUI.mount({ $, window: {}, document: null, bind: false, shared: { devGen: 0 }, installing, api: async path => answers[path] ?? {} });
  const shown = () => [/On the Frame/.test($('questApps').innerHTML), /Install again/.test($('metaApps').innerHTML)];
  await store.loadQuest(); await store.loadMeta();
  assert.deepEqual(shown(), [false, false]);
  await store.loadAndroid();
  assert.deepEqual(shown(), [true, true], 'read after the list');
  store.dropLists();
  assert.deepEqual(shown(), [false, false], 'that was the other headset');
  installing.add('quest:org.example.game');
  await store.loadAndroid();
  assert.deepEqual(shown(), [false, true], 'a running import keeps its button');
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
