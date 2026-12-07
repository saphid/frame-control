// Standalone Node unit tests for the modularized UI assets (Wave 3 B10a):
// ui/connection-ui.js, ui/capture-ui.js, ui/store-ui.js, ui/input-pad.js, ui/app.css, ui/index.html.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const ConnectionUI = require('../ui/connection-ui.js');
const CaptureUI = require('../ui/capture-ui.js');
const StoreUI = require('../ui/store-ui.js');
const InputPad = require('../ui/input-pad.js');

const ROOT = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(ROOT, 'ui', 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(ROOT, 'ui', 'app.css'), 'utf8');

function mockDom() {
  const elements = new Map();
  const makeClassList = () => {
    const s = new Set();
    return {
      add(k) { s.add(k); },
      remove(k) { s.delete(k); },
      toggle(k, on) { if (on === undefined) on = !s.has(k); on ? s.add(k) : s.delete(k); return on; },
      contains: k => s.has(k),
    };
  };
  const el = id => {
    if (!elements.has(id)) {
      elements.set(id, {
        id, hidden: false, disabled: false, open: false, innerHTML: '', textContent: '', value: '', checked: false,
        dataset: {}, style: {}, classList: makeClassList(), children: [],
        setAttribute(k, v) { this[k] = v; },
        removeAttribute(k) { delete this[k]; },
        querySelector() { return null; },
        querySelectorAll() { return []; },
        append(node) { if (node) node.parentNode = this; },
        prepend(node) { if (node) node.parentNode = this; },
        insertAdjacentHTML(_p, chunk) { this.innerHTML += chunk; },
        scrollIntoView() {},
        showModal() { this.open = true; },
        close() { this.open = false; },
        focus() { this.focused = true; },
        blur() { this.focused = false; },
        addEventListener() {},
        removeEventListener() {},
      });
    }
    return elements.get(id);
  };
  const doc = {
    hidden: false,
    title: '',
    activeElement: null,
    getElementById: el,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    body: { addEventListener() {}, append() {} },
  };
  const win = {
    scrollY: 0,
    scrollTo() {},
    addEventListener() {},
    location: { hash: '#apps' },
    history: { pushState(_s, _t, u) { win.location.hash = u; } },
  };
  return { doc, win, el, elements };
}

test('index.html loads app.css and the 4 UMD modules, fixes initial .on state, and drops dead legacy F-Droid markup', () => {
  assert.ok(html.includes('<link rel="stylesheet" href="/app.css">'), 'links external stylesheet');
  assert.ok(!html.includes('<style>'), 'inline <style> block extracted to ui/app.css');
  assert.ok(css.includes(':root {') && css.length > 50000, 'ui/app.css holds extracted styles');
  for (const script of ['/connection-ui.js', '/capture-ui.js', '/store-ui.js', '/input-pad.js']) {
    assert.ok(html.includes(`<script src="${script}"></script>`), `loads ${script}`);
  }
  // Initial active page matches top nav (#apps).
  assert.match(html, /<a href="#apps" class="on"/);
  assert.match(html, /<div class="page on" data-page="apps">/);
  assert.match(html, /<div class="page" data-page="home">/);
  // Dead legacy double-hidden F-Droid markup is removed.
  for (const deadId of ['id="catCount"', 'id="catQ"', 'id="catCat"', 'id="catChips"', 'id="catGrid"', 'id="catMore"']) {
    assert.ok(!html.includes(deadId), `dead legacy markup ${deadId} removed`);
  }
});

test('ConnectionUI exports pure helpers, idle polling backoff, comfort gating, and tab_viewed telemetry', () => {
  assert.equal(ConnectionUI.asClause('Wi-Fi dropped'), 'wi-Fi dropped');
  assert.equal(ConnectionUI.sameSubnet('192.168.1.5', '192.168.1.20'), true);
  assert.equal(ConnectionUI.sameSubnet('192.168.1.5', '10.0.0.2'), false);
  assert.equal(ConnectionUI.primaryPage('devices'), 'settings');
  assert.equal(ConnectionUI.primaryPage('capture'), 'tools');

  const { doc, win, el } = mockDom();
  const scheduled = [];
  const telemetry = [];
  const shared = { state: null, stateReceivedAt: null, stateRead: { valid: false, error: null }, online: true, devGen: 1, statusReady: true, telemetryReady: false, volTimer: null };
  const ui = ConnectionUI.mount({
    document: doc,
    window: win,
    location: win.location,
    history: win.history,
    $: el,
    shared,
    setTimeout: (fn, ms) => { scheduled.push(ms); return scheduled.length; },
    clearTimeout() {},
    pageEvent: (ev, props) => telemetry.push([ev, props]),
    startPolling: false,
  });

  // Status polling schedule: 30s online, 8s offline.
  shared.online = true;
  ui.schedule();
  assert.equal(scheduled.at(-1), 30000);
  shared.online = false;
  ui.schedule();
  assert.equal(scheduled.at(-1), 8000);

  // PR #926 comfort idle polling backoff: stops off-view when idle, 15s when active, 60s when hidden.
  shared.online = true;
  scheduled.length = 0;
  ui.comfortActive = false;
  ui.scheduleComfortPoll();
  assert.equal(scheduled.length, 0, 'idle comfort polling stops off-view');
  ui.comfortActive = true;
  ui.scheduleComfortPoll();
  assert.equal(scheduled.at(-1), 5000, 'active comfort polls every 5s when visible');
  doc.hidden = true;
  ui.scheduleComfortPoll();
  assert.equal(scheduled.at(-1), 30000, 'comfort polling backs off to 30s when hidden');

  // tab_viewed telemetry queues until telemetryReady and deduplicates.
  doc.hidden = false;
  win.location.hash = '#games';
  ui.showPage();
  assert.deepEqual(telemetry, []);
  shared.telemetryReady = true;
  ui.flushPendingTabs();
  assert.deepEqual(telemetry, [['tab_viewed', { tab: 'games' }]]);
  ui.showPage();
  assert.equal(telemetry.length, 1);

  ui.destroy();
});

test('CaptureUI exports pure helpers and mounts cleanly in Node', () => {
  assert.equal(CaptureUI.panelKey({ display: ':0', window: '0x123' }), ':0/0x123');
  assert.equal(CaptureUI.panelKey(null), null);
  assert.equal(CaptureUI.clock(125), '2:05');
  assert.equal(CaptureUI.megabytes(2.5e9), '2.5 GB');
  assert.equal(CaptureUI.megabytes(5e6), '5 MB');
  assert.deepEqual(CaptureUI.nalTypes(new Uint8Array([0, 0, 1, 0x67, 0, 0, 1, 0x68, 0, 0, 1, 0x65])), [7, 8, 5]);

  const { doc, win, el } = mockDom();
  const shared = { state: null, online: true };
  let page = 'apps';
  const ui = CaptureUI.mount({
    document: doc,
    window: win,
    $: el,
    shared,
    startPolling: false,
    hooks: { getPage: () => page },
  });
  ui.autoSync.s = { screenshots: false, clips: false };
  assert.equal(ui.shouldPollShots(), false);
  page = 'capture';
  assert.equal(ui.shouldPollShots(), true);
  ui.showRec({ state: 'recording', elapsed: 65, limit: 300, audio: true });
  assert.equal(el('recBtn').textContent, 'Stop');
  assert.match(el('recStatus').textContent, /Recording 1:05/);
  ui.destroy();
});

test('StoreUI exports Flatpak quick picks, First-Day Essentials, Steam & source helpers, and mounts cleanly', () => {
  assert.ok(Array.isArray(StoreUI.QUICK) && StoreUI.QUICK.length >= 6);
  assert.ok(Array.isArray(StoreUI.FIRST_DAY_ITEMS) && StoreUI.FIRST_DAY_ITEMS.length >= 3);
  assert.equal(StoreUI.STEAM_TAG_LIMIT, 5);
  assert.deepEqual(StoreUI.installLinkRequest('https://example.com/a.apk'), { kind: 'url', target: 'https://example.com/a.apk' });
  assert.throws(() => StoreUI.installLinkRequest('javascript:alert(1)'));
  assert.equal(StoreUI.price({ final: 1999, initial: 1999, discount: 0, currency: '' }), '19.99');
  assert.equal(StoreUI.decodeLenient('abc%20def%ZZ'), 'abc def%ZZ');

  const { doc, win, el } = mockDom();
  const shared = { state: null, stateRead: { valid: true, error: null }, online: true, devGen: 1 };
  const ui = StoreUI.mount({
    document: doc,
    window: win,
    location: win.location,
    $: el,
    shared,
    bind: false,
  });
  ui.renderFirstDay({ hostname: 'Frame', flatpaks: [{ id: StoreUI.FIRST_DAY_ITEMS[0].flatpak }] });
  assert.equal(el('firstDayCard').hidden, false);
  assert.match(el('firstDayList').innerHTML, /Installed/);
  ui.destroy();
});

test('InputPad exports EVDEV/key helpers and mounts cleanly in Node', async () => {
  assert.deepEqual(InputPad.padKey({ code: 'KeyA', key: 'a' }), { key: 'a' });
  assert.deepEqual(InputPad.padKey({ code: 'Enter', key: 'Enter' }), { specialKey: 12 });
  assert.equal(InputPad.padKey({ code: 'Unknown', key: 'Dead' }), null);
  assert.deepEqual(
    InputPad.ctrlKeepable([{ dx: 5, dy: 5 }, { fx: 0.2, fy: 0.3 }, { fx: 0.4, fy: 0.5 }, { button: 1, down: true }]),
    [{ fx: 0.4, fy: 0.5 }, { button: 1, down: true }],
  );

  const { doc, win, el } = mockDom();
  const sent = [];
  const ui = InputPad.mount({
    document: doc,
    window: win,
    $: el,
    api: async (p, body) => { sent.push({ p, body }); return { state: 'on' }; },
    bind: false,
  });
  ui.pad.state = 'ready';
  ui.padSend({ specialKey: 12 });
  await Promise.resolve();
  assert.equal(sent.length, 1);
  assert.equal(sent[0].p, '/api/input');
  assert.deepEqual(sent[0].body.events, [{ specialKey: 12 }]);
  ui.destroy();
});
