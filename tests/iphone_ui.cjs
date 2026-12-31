// The iPhone part of the phone notifications page (ui/iphone-ui.js). Run: node --test tests/iphone_ui.cjs
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const PhoneUI = require('../ui/phone-ui.js');
const UI = require('../ui/iphone-ui.js');

const html = fs.readFileSync(path.join(__dirname, '..', 'ui/index.html'), 'utf8');

function fakePage() {
  const els = {};
  for (const id of ['iphoneToggle', 'iphoneStatus', 'iphoneError', 'iphoneButtons', 'phonePrivacy',
    'phoneToggle', 'phoneStatus', 'phoneError', 'phoneTest', 'phoneRequests', 'phonePhones', 'phonePrivacyStatus']) {
    els[id] = { textContent: '', innerHTML: '', hidden: false, value: 'full', disabled: false, handlers: {},
      addEventListener(kind, fn) { this.handlers[kind] = fn; } };
  }
  const timers = [], calls = [];
  const env = { hash: '#phone', online: true, reply: { enabled: false, state: 'off' } };
  const card = PhoneUI.mount({
    iphone: UI,
    document: { getElementById: id => els[id] },
    api: async (url, body) => {
      if (url === '/api/phone') return { enabled: false, privacy: 'full' };
      calls.push([url, body]);
      const r = await env.reply;
      if (r instanceof Error) throw r;
      return { privacy: body.privacy || 'full', ...r,
        ...(body.action === 'enable' ? { privacyRevision: '1'.repeat(32) } : {}) };
    },
    online: () => env.online, location: { get hash() { return env.hash; } },
    setTimer: (fn, ms) => { timers.push([fn, ms]); return timers.length; }, clearTimer: () => {},
  });
  const click = dataset => els.iphoneButtons.handlers.click({ target: { closest: () => ({ dataset }) } });
  return { els, timers, calls, env, card, click };
}

test('every control is on the phone notifications page', () => {
  const section = html.slice(html.indexOf('id="phone"'), html.indexOf('id="pad"'));
  for (const id of ['iphoneToggle', 'iphoneStatus', 'iphoneError', 'iphoneButtons', 'phonePrivacy']) {
    assert.equal(section.split(`id="${id}"`).length, 2, id);
  }
  assert.ok(html.indexOf('<script src="/iphone-ui.js"></script>') < html.indexOf('FramePhoneUI.mount('));
});

test('every state says something, and everything a phone names is escaped', () => {
  const evil = '<img src=x>"';
  for (const state of ['no_bluetooth', 'unpaired', 'connecting', 'connected', 'needs_repair', 'pair_conflict', 'pair_open',
    'pair_confirm', 'pair_wait', 'forget_failed', 'forgetting', 'pair_verify', 'pair_done', 'pair_failed', 'starting']) {
    const s = { enabled: true, state, phone: evil, code: evil, address: evil, old: [{ name: evil, address: evil }] };
    assert.ok(UI.view(s)[0], state);
    assert.ok(!UI.buttonsHtml(s).includes('<img'), state);
  }
  assert.match(UI.view({ enabled: false, state: 'connected' })[0], /^Off/);
});

test('pairing sends the code that was on screen; without a code it can only be refused', async () => {
  const { els, calls, env, card, click } = fakePage();
  const prompt = 'a'.repeat(32);
  env.reply = { enabled: true, state: 'pair_confirm', prompt, code: '048213' };
  await card.refresh();
  assert.equal(els.iphoneStatus.textContent, 'Does the iPhone show 048213?');
  assert.match(els.iphoneButtons.innerHTML, /data-iphone-action="confirm" data-code="048213"/);
  await click({ iphoneAction: 'confirm', prompt, code: '048213' });
  assert.deepEqual(calls.at(-1), ['/api/iphone', { action: 'confirm', prompt, code: '048213' }]);
  const sent = calls.length;
  await click({ iphoneAction: 'removeold', address: 'AA:BB:CC:DD:EE:FF' });
  await click({ iphoneAction: 'pairanyway' });
  assert.equal(calls.length, sent, 'ignore old controls without a list identity');
  assert.doesNotMatch(UI.buttonsHtml({ enabled: true, state: 'pair_confirm', code: '' }), /"confirm"/);
});

test('turning on sends the shared privacy choice, and a change to it only while on', async () => {
  const { els, calls, env, card } = fakePage();
  await card.refresh();
  els.phonePrivacy.value = 'app';
  await els.phonePrivacy.handlers.change();
  assert.equal(calls.length, 1);
  env.reply = { enabled: true, state: 'unpaired' };
  await els.iphoneToggle.handlers.click();
  assert.deepEqual(calls.at(-1), ['/api/iphone', { action: 'enable', privacy: 'app', privacyRevision: 'initial' }]);
  await els.phonePrivacy.handlers.change();
  assert.deepEqual(calls.at(-1), ['/api/iphone', { action: 'options', privacy: 'app' }]);
  await els.iphoneToggle.handlers.click();
  assert.deepEqual(calls.at(-1), ['/api/iphone', { action: 'disable' }]);
});

test('a poll cannot hide an action error or undo an action', async () => {
  const { els, env, card, timers } = fakePage();
  await card.refresh();
  env.reply = new Error('Frame Notify is running');
  await els.iphoneToggle.handlers.click();
  env.reply = { enabled: false, state: 'off' };
  await timers.at(-1)[0]();
  assert.equal(els.iphoneError.textContent, 'Frame Notify is running');
  let late;
  env.reply = new Promise(done => { late = done; });
  const poll = card.refresh();
  env.reply = { enabled: true, state: 'unpaired' };
  await els.iphoneToggle.handlers.click();
  late({ enabled: false, state: 'off' });
  await poll;
  assert.equal(els.iphoneToggle.textContent, 'Turn off');
  assert.equal(els.iphoneError.hidden, true);
});

test('polls only while the page is open and the Frame is online', async () => {
  const { calls, env, card, timers } = fakePage();
  env.hash = '#tools';
  await card.refresh();
  assert.deepEqual([calls.length, timers.length], [0, 0]);
  env.hash = '#phone';
  env.online = false;
  await card.refresh();
  assert.deepEqual([calls.length, timers.at(-1)[1]], [0, PhoneUI.POLL_MS]);
});
