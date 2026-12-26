// Phone notifications card (ui/phone-ui.js): escaping and when it polls. Run: node --test tests/phone_ui.cjs
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const PhoneUI = require('../ui/phone-ui.js');
const Connection = require('../ui/connection-ui.js');

const ROOT = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(ROOT, 'ui/index.html'), 'utf8');

function fakePage() {
  const els = {};
  const el = () => ({ textContent: '', innerHTML: '', hidden: false, value: 'full', disabled: false, handlers: {},
    addEventListener(kind, fn) { this.handlers[kind] = fn; } });
  for (const id of ['phoneToggle', 'phonePrivacy', 'phoneStatus', 'phoneCounts', 'phoneError', 'phoneRequests', 'phonePhones', 'phoneTest']) els[id] = el();
  const timers = [];
  const calls = [], targets = [];
  const env = { hash: '#comfort', online: true, connDevice: 'A', reply: { enabled: false, privacy: 'full', phones: [], pairingRequests: [] } };
  const card = PhoneUI.mount({
    document: { getElementById: id => els[id], querySelectorAll: () => [els.phoneToggle, els.phoneTest, els.phonePrivacy] },
    getDevice: () => env.connDevice,
    api: async (url, body, device) => {
      calls.push([url, body]);
      targets.push(device);
      if (env.reply instanceof Error) throw env.reply;
      return env.reply;
    },
    online: () => env.online,
    location: { get hash() { return env.hash; } },
    setTimer: (fn, ms) => { timers.push([fn, ms]); return timers.length; },
    clearTimer: () => {},
  });
  return { els, timers, calls, targets, env, card };
}

test('the card is on the tools page with its script', () => {
  assert.match(html, /<section class="panel" id="phone"/);
  assert.match(html, /<a href="#phone"><span>Phone notifications<\/span>/);
  assert.ok(html.indexOf('<script src="/phone-ui.js"></script>') < html.indexOf('FramePhoneUI.mount('));
  assert.equal(Connection.SECTION_PAGE.phone, 'tools');
  assert.equal(Connection.TOOL_TITLES.phone, 'Phone notifications');
});

const headsetA = { enabled: true, worker: true, daemon: true, name: 'KDE A', privacy: 'app',
  pairingRequests: [{ id: 'new', name: 'Request A', key: '12345678' }],
  phones: [{ id: 'p', name: 'Phone A', reachable: true }] };

for (const closed of [false, true]) {
  test(`switching headsets clears the ${closed ? 'closed' : 'open'} card and ignores late replies`, async () => {
    const { els, env, card, targets, timers } = fakePage();
    const connection = Connection.mount({ window: env, bind: false, api: async () => ({ devices: [] }) });
    env.framePhoneCard = card;
    const select = id => connection.onConnection({ phase: 'connecting', now: 1, device: { id, name: id } });
    select('A');
    env.hash = '#phone';
    env.reply = headsetA;
    await card.refresh();
    assert.match(els.phonePhones.innerHTML, /Phone A/);
    let resolve;
    env.reply = new Promise(done => { resolve = done; });
    const late = closed ? els.phoneTest.handlers.click() : card.refresh();
    if (closed) {
      env.hash = '#tools';
      await card.refresh();
    }
    select('B');
    assert.equal(card.state(), null);
    assert.doesNotMatch(els.phoneStatus.textContent, /KDE A/);
    assert.equal(els.phonePhones.innerHTML + els.phoneRequests.innerHTML, '');
    assert.ok(els.phoneToggle.disabled && els.phoneTest.disabled && els.phonePrivacy.disabled);
    assert.deepEqual(targets, ['A', 'A']);
    env.reply = { enabled: false, privacy: 'full' };
    env.hash = '#phone';
    await (closed ? card.refresh() : timers.at(-1)[0]());
    assert.deepEqual(targets, ['A', 'A', 'B']);
    resolve(headsetA);
    await late;
    assert.equal(card.state().enabled, false);
    assert.equal(els.phonePhones.innerHTML, '');
    assert.equal(els.phoneToggle.disabled, false);
    assert.equal(els.phoneTest.disabled, true);
    assert.equal(els.phonePrivacy.value, 'full');
    connection.destroy();
  });
}

for (const action of ['unpair', 'disable']) {
  test(`${action} cannot act on B while the card still shows A`, async () => {
    const { els, env, card, targets, calls } = fakePage();
    env.hash = '#phone';
    env.reply = headsetA;
    await card.refresh();
    const click = () => action === 'disable' ? els.phoneToggle.handlers.click()
      : els.phonePhones.handlers.click({ target: { closest: () => ({ dataset: { phoneAction: action, device: 'p' } }) } });
    env.connDevice = 'B';
    await click();
    assert.equal(calls.length, 1);
    env.connDevice = 'A';
    await card.refresh();
    await click();
    assert.equal(calls.at(-1)[1].action, action);
    assert.deepEqual(targets, ['A', 'A', 'A']);
  });
}

test('everything a phone names is escaped', () => {
  const evil = '<img src=x onerror=alert(1)>"\'';
  const s = { enabled: true, pairingRequests: [{ id: 'a"b', name: evil, key: evil }],
    phones: [{ id: 'c"d', name: evil, reachable: true }] };
  for (const out of [PhoneUI.requestsHtml(s), PhoneUI.phonesHtml(s)]) {
    assert.ok(!out.includes('<img'), out);
    assert.ok(out.includes('&lt;img src=x onerror=alert(1)&gt;&quot;&#39;'));
    assert.ok(out.includes('data-device="a&quot;b"') || out.includes('data-device="c&quot;d"'));
  }
  assert.match(PhoneUI.requestsHtml(s), /Key: /);
});

test('offline or unreachable phones get no unpair; off shows nothing about phones', () => {
  const s = { enabled: true, phones: [{ id: 'p', name: 'Pixel', reachable: false }], pairingRequests: [] };
  assert.match(PhoneUI.phonesHtml(s), /data-phone-action="unpair" data-device="p" disabled/);
  assert.equal(PhoneUI.phonesHtml({ ...s, enabled: false }), '');
  assert.equal(PhoneUI.requestsHtml({ enabled: false, pairingRequests: [{ id: 'x', name: 'x', key: 'k' }] }), '');
  assert.match(PhoneUI.statusText({ enabled: false }), /^Off\./);
  assert.match(PhoneUI.statusText({ enabled: true, worker: true, daemon: true, name: 'Steam Frame', shown: 2, skipped: 1 }),
    /pair with “Steam Frame”/);
});

test('polls every 3 s only while the card is open and the Frame is online', async () => {
  const { timers, calls, env, card } = fakePage();
  await card.refresh();
  assert.deepEqual([calls.length, timers.length], [0, 0], 'closed: no requests, no timer');
  env.hash = '#phone';
  env.online = false;
  await card.refresh();
  assert.deepEqual([calls.length, timers.length], [0, 1], 'offline: waits without asking');
  env.online = true;
  await timers.at(-1)[0]();
  assert.deepEqual(calls, [['/api/phone', { action: 'status' }]]);
  assert.equal(timers.at(-1)[1], PhoneUI.POLL_MS);
  assert.equal(PhoneUI.POLL_MS, 3000);
  env.hash = '#tools';
  await timers.at(-1)[0]();
  assert.equal(calls.length, 1, 'closed again: stops');
  assert.equal(timers.length, 2);
});

test('distinguishes lost Frame, restarting helper and sleeping phone, then recovers', async () => {
  const { els, env, card } = fakePage();
  env.hash = '#phone';
  const connected = { enabled: true, worker: true, daemon: true, name: 'Frame',
    phones: [{ id: 'p', name: 'Pixel', reachable: true }] };
  env.reply = connected;
  await card.refresh();
  assert.match(els.phonePhones.innerHTML, /Connected/);
  assert.doesNotMatch(els.phoneStatus.textContent, /pair with/);
  assert.match(els.phoneStatus.textContent, /notification access/i);
  env.online = false;
  await card.refresh();
  assert.match(els.phoneStatus.textContent, /Waiting for the Frame/);
  assert.equal(els.phonePhones.innerHTML, '');
  assert.ok(els.phoneToggle.disabled && els.phoneTest.disabled && els.phonePrivacy.disabled);
  env.online = true;
  env.reply = new Error('Permission denied');
  await card.refresh();
  assert.equal(els.phoneError.textContent, 'Permission denied');
  assert.equal(els.phonePhones.innerHTML, '');
  env.reply = { enabled: true, worker: true, daemon: false, phones: [] };
  await card.refresh();
  assert.match(els.phoneStatus.textContent, /Waiting for KDE Connect/);
  assert.equal(els.phonePhones.innerHTML, '');
  assert.equal(els.phoneToggle.disabled, false);
  env.reply = { ...connected, restarts: 1, shown: 2, skipped: 1, phones: [{ ...connected.phones[0], reachable: false }] };
  await card.refresh();
  assert.match(els.phoneStatus.textContent, /Wi-Fi/);
  assert.match(els.phoneStatus.textContent, /battery/i);
  assert.match(els.phoneCounts.textContent, /Shown 2, skipped 1.*restart.*1/i);
  assert.match(els.phonePhones.innerHTML, /Not connected/);
  env.reply = connected;
  await card.refresh();
  assert.equal(els.phoneError.hidden, true);
  assert.match(els.phonePhones.innerHTML, /Connected/);
  assert.doesNotMatch(els.phoneCounts.textContent, /restart/i);
  assert.equal(els.phoneTest.disabled, false);
  assert.equal(els.phonePrivacy.disabled, false);
});

test('App name only survives address changes on A and clears when switching to B', async () => {
  const { els, env, card, calls } = fakePage();
  env.framePhoneCard = card;
  env.hash = '#phone';
  const connection = Connection.mount({ window: env, bind: false, api: async () => ({ devices: [] }) });
  const route = (id, generation) => connection.onConnection({
    phase: 'connecting', device: { id, name: id }, route_generation: generation, now: 1,
  });
  route('A', 1);
  await card.refresh();
  els.phonePrivacy.value = 'app';
  els.phonePrivacy.handlers.change();
  route('A', 2);
  assert.equal(els.phoneToggle.disabled, true);
  env.online = false;
  await card.refresh();
  route('A', 3);
  env.online = true;
  await card.refresh();
  await els.phoneToggle.handlers.click();
  assert.deepEqual(calls.at(-1)[1], { action: 'enable', privacy: 'app' });

  // The fixture still reports off. A pending preference must not follow us to B.
  els.phonePrivacy.value = 'app';
  els.phonePrivacy.handlers.change();
  route('B', 4);
  await card.refresh();
  assert.equal(els.phonePrivacy.value, 'full');
  connection.destroy();
});

test('a poll cannot reset a privacy choice or hide an action error', async () => {
  const { els, env, card, timers } = fakePage();
  env.hash = '#phone';
  await card.refresh();
  els.phonePrivacy.value = 'app';
  els.phonePrivacy.handlers.change();
  await timers.at(-1)[0]();
  assert.equal(els.phonePrivacy.value, 'app');
  env.reply = new Error('Pairing failed');
  await els.phoneToggle.handlers.click();
  assert.equal(els.phoneError.hidden, false);
  assert.equal(els.phoneError.textContent, 'Pairing failed');
  assert.equal(els.phoneTest.disabled, true);
});

test('a late poll cannot overwrite a successful change', async () => {
  const { els, env, card } = fakePage();
  env.hash = '#phone';
  await card.refresh();
  let resolve;
  env.reply = new Promise(done => { resolve = done; });
  const pending = card.refresh();
  env.reply = { enabled: true, worker: true, privacy: 'app' };
  await els.phoneToggle.handlers.click();
  resolve({ enabled: false, privacy: 'full' });
  await pending;
  assert.equal(els.phoneToggle.textContent, 'Turn off');
});

test('buttons send the action and the phone', async () => {
  const { els, calls, env, card } = fakePage();
  env.hash = '#phone';
  await card.refresh();
  els.phonePrivacy.value = 'app';
  await els.phoneToggle.handlers.click();
  assert.deepEqual(calls.at(-1), ['/api/phone', { action: 'enable', privacy: 'app' }]);
  env.reply = { enabled: true, privacy: 'app', phones: [], pairingRequests: [{ id: 'pixel_1', name: 'Pixel', key: '822d5c02' }] };
  await card.refresh();
  assert.equal(els.phoneToggle.textContent, 'Turn off');
  const button = { dataset: { phoneAction: 'accept', device: 'pixel_1', key: '822d5c02' } };
  await els.phoneRequests.handlers.click({ target: { closest: () => button } });
  assert.deepEqual(calls.at(-1), ['/api/phone', { action: 'accept', device: 'pixel_1', key: '822d5c02' }]);
  await els.phoneToggle.handlers.click();
  assert.deepEqual(calls.at(-1), ['/api/phone', { action: 'disable' }]);
});
