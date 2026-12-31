// Both phone cards share one selector. Use the page's real mounting code and device headers.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const read = file => fs.readFileSync(require.resolve('../ui/' + file), 'utf8');
const html = read('index.html');
const flush = () => new Promise(resolve => setImmediate(resolve));
const address = '02:00:00:00:00:01';

async function page({ shared, android = false, state = 'needs_repair', privacy = 'full', ...fields } = {}) {
  const elements = new Map(), listeners = new Map(), posts = [];
  function listen(key, fn) {
    if (!listeners.has(key)) listeners.set(key, []);
    listeners.get(key).push(fn);
  }
  function fire(key, event) {
    for (const fn of listeners.get(key) || []) fn(event);
  }
  function el(id) {
    if (!elements.has(id)) elements.set(id, {
      id, textContent: '', innerHTML: '', value: 'full', hidden: false, disabled: false,
      addEventListener: (kind, fn) => listen(id + kind, fn),
    });
    return elements.get(id);
  }
  const saved = shared || { privacy, version: 1, iphone: { enabled: state !== 'off', state, phone: 'Test phone', address, ...fields },
    phone: { enabled: android, blockedBy: android ? 'android' : null } };
  const snapshotOf = card => ({ ...card, privacy: saved.privacy, privacyRevision: saved.version.toString(16).padStart(32, '0') });
  const gates = [];
  async function fetch(url, options) {
    const card = saved[url.slice('/api/'.length)];
    const body = JSON.parse(options.body);
    const index = gates.findIndex(g => g.action === body.action && (!g.url || g.url === url));
    const held = index < 0 ? null : gates.splice(index, 1)[0];
    if (body.action !== 'status') posts.push({ url, device: options.headers['X-Frame-Device'], ...body });
    if (held?.phase === 'beforeRead') await held.wait;
    const snapshot = snapshotOf(card);
    if (held?.phase === 'normal' && !(await held.wait)) {
      return { ok: false, status: 409, json: async () => ({ error: 'Save failed' }) };
    }
    const commit = () => {
      if ((body.privacy === 'full' || body.action === 'enable') &&
          body.privacyRevision !== snapshotOf(card).privacyRevision) return false;
      if (body.action === 'enable') Object.assign(card, { enabled: true, state: 'unpaired' });
      if (body.action === 'options' || body.action === 'enable') {
        saved.privacy = body.privacy;
        saved.version++;
      }
      return true;
    };
    if (held?.phase === 'lostBeforeCommit') {
      held.commit = commit;
      await held.wait;
      throw new Error('Reply lost while handler still running');
    }
    if (!commit()) return { ok: false, status: 409, json: async () => ({ error: 'Setting changed' }) };
    const data = body.action === 'status' ? snapshot : snapshotOf(card);
    if (held?.phase === 'afterCommit' && !(await held.wait)) throw new Error('Reply lost');
    return { ok: true, status: 200, json: async () => data };
  }
  const ctx = vm.createContext({
    UI_KEY: 'fixture', fetch, online: true, location: { hash: '#phone' },
    document: { getElementById: el, querySelectorAll: () => [...elements.values()] },
    addEventListener: listen, connDevice: 'A', setTimeout: () => 1, clearTimeout() {},
  });
  const notices = [];
  Object.defineProperty(el('phonePrivacyStatus'), 'textContent', {
    get: () => notices.at(-1) || '',
    set: text => notices.push(text),
  });
  ctx.window = ctx;
  vm.runInContext(html.slice(html.indexOf('let devGen = 0;'), html.indexOf('// What a panel shows')), ctx);
  const cards = html.slice(html.indexOf('<script src="/phone-ui.js">'), html.indexOf('<script src="/nxnative.js">'));
  for (const [, src, inline] of cards.matchAll(/<script(?: src="\/([^"]+)")?>([\s\S]*?)<\/script>/g)) {
    vm.runInContext(src ? read(src) : inline, ctx);
  }
  await flush();
  function navigate(hash) {
    ctx.location.hash = hash;
    fire('hashchange');
  }
  return {
    saved, posts, notices, el, card: ctx.framePhoneCard,
    confirmApp() { fire('phoneConfirmAppclick'); },
    hold(action, { url, phase = 'normal' } = {}) {
      let resolve;
      const gate = { action, url, phase, wait: new Promise(done => { resolve = done; }) };
      gates.push(gate);
      const release = async (success = true) => {
        assert.ok(!gates.includes(gate), 'expected a pending ' + action);
        resolve(success);
        await flush();
      };
      release.started = () => !gates.includes(gate);
      release.commit = () => gate.commit();
      return release;
    },
    choose(value) {
      assert.equal(el('phonePrivacy').disabled, false);
      this.lateChange(value);
    },
    lateChange(value) {
      el('phonePrivacy').value = value;
      fire('phonePrivacychange');
    },
    visibleText: () => [...elements.values()].filter(e => !e.hidden).map(e => e.textContent).join(' '),
    async reopen() { navigate('#tools'); navigate('#phone'); await flush(); },
    switchTo(device) { ctx.connDevice = device; vm.runInContext('devGen++', ctx); },
    click(action, card = 'iphone') {
      if (action === 'test') return fire('phoneTestclick');
      if (action === 'enable' || action === 'disable') return fire(card + 'Toggleclick');
      const id = action === 'closeapp' ? 'phoneRequests' : 'iphoneButtons';
      const tag = el(id).innerHTML.match(/<button [^>]+>/g)?.find(t => t.includes('-action="' + action + '"'));
      if (!tag || /\bdisabled\b/.test(tag)) return;
      const dataset = {};
      for (const [, key, value] of tag.matchAll(/data-([\w-]+)="([^"]*)"/g)) {
        dataset[key.replace(/-([a-z])/g, (_, c) => c.toUpperCase())] = value;
      }
      fire(id + 'click', { target: { closest: () => ({ dataset }) } });
    },
  };
}

for (const card of ['phone', 'iphone']) {
  test(card + ' late full handler cannot overwrite the acknowledged app-only choice', async () => {
    const p = await page({ state: 'off', privacy: 'full' });
    const late = p.hold('options', { phase: 'lostBeforeCommit' });
    p.click('enable', card);
    await flush();
    p.choose('app');
    await late();
    await p.reopen();
    assert.equal(p.saved.privacy, 'app');
    assert.equal(p.el('phonePrivacyStatus').textContent, '');
    late.commit();
    assert.equal(p.saved.privacy, 'app');
    assert.equal(p.el('phonePrivacy').value, 'app');
  });

  test(card + ' activation can commit after the reply is lost and both status reads say off', async () => {
    const p = await page({ state: 'off', privacy: 'full' });
    const lost = p.hold('enable', { phase: 'lostBeforeCommit', url: '/api/' + card });
    p.click('enable', card);
    p.choose('app');
    await lost();
    await p.reopen();
    assert.equal(p.saved.phone.enabled || p.saved.iphone.enabled, false);
    assert.equal(p.posts.filter(r => r.action === 'enable').length, 1);
    lost.commit();
    assert.equal(p.saved.privacy, 'app', 'even before the next poll, activation must be restrictive');
    const misleading = p.saved.privacy === 'full' && p.el('phonePrivacy').value === 'app'
      && !p.el('phonePrivacyStatus').textContent;
    await p.reopen();
    await p.reopen();
    assert.equal(p.saved.privacy, 'app', 'the stricter edit must survive the intermediate off snapshots');
    assert.equal(misleading, false, 'the app-only choice must not look saved before it is safe');
    assert.equal(p.el('phonePrivacy').value, 'app');
    assert.equal(p.el('phonePrivacyStatus').textContent, '');
    assert.equal(p.saved[card].enabled, true);
    assert.equal(p.el(card + 'Error').hidden, true, 'fresh activation status resolves the transport error');
    assert.equal(p.saved[card === 'phone' ? 'iphone' : 'phone'].enabled, false);
    assert.deepEqual(p.posts.filter(r => r.action === 'enable').map(r => [r.device, r.url]), [['A', '/api/' + card]]);
    assert.ok(p.posts.filter(r => r.action === 'options').every(r => r.device === 'A' && r.privacy === 'app'));
  });

  test(card + ' grants full text only after a successful activation reply', async () => {
    const p = await page({ state: 'off', privacy: 'full' });
    const reply = p.hold('enable', { phase: 'afterCommit' });
    p.click('enable', card);
    assert.equal(p.saved.privacy, 'app');
    assert.match(p.el('phonePrivacyStatus').textContent, /saving/i);
    await reply();
    assert.equal(p.saved.privacy, 'full');
    assert.deepEqual(p.posts.map(r => [r.url, r.action, r.privacy]),
      [['/api/' + card, 'enable', 'app'], ['/api/' + card, 'options', 'full']]);
  });

  test(card + ' does not promote a lost activation to full without an acknowledgement', async () => {
    const p = await page({ state: 'off', privacy: 'full' });
    const reply = p.hold('enable', { phase: 'afterCommit' });
    p.click('enable', card);
    await reply(false);
    await p.reopen();
    assert.equal(p.saved.privacy, 'app');
    assert.equal(p.el('phonePrivacy').value, 'app');
    assert.deepEqual(p.posts.map(r => [r.action, r.privacy]), [['enable', 'app']]);
  });
}

test('delayed activation cannot borrow the newer app-only confirmation from another window', async () => {
  const a = await page({ state: 'off', privacy: 'full' });
  const finish = a.hold('enable', { phase: 'afterCommit' });
  a.click('enable');
  const b = await page({ shared: a.saved });
  b.choose('full');
  await flush();
  assert.equal(b.saved.privacy, 'full');
  b.choose('app');
  await flush();
  assert.equal(b.saved.privacy, 'app');
  await finish();
  await a.reopen();
  assert.equal(a.saved.privacy, 'app');
  assert.equal(a.el('phonePrivacy').value, 'app');
  assert.equal(b.el('phonePrivacy').value, 'app');
  assert.ok(a.posts.filter(r => r.privacy === 'full').length <= 1, 'never retry a conflict');
});

test('app-only reconfirmed during lost activation invalidates another window’s pending full write', async () => {
  const a = await page({ state: 'off', privacy: 'full' });
  const enable = a.hold('enable', { phase: 'afterCommit' });
  a.click('enable');
  const b = await page({ shared: a.saved });
  const full = b.hold('options');
  b.choose('full');
  a.choose('app');
  await enable(false);
  await full();
  assert.equal(a.saved.privacy, 'app');
});

for (const transport of ['phone', 'iphone']) {
  test(transport + ' never announces a delayed confirmation superseded in another window', async () => {
    const b = await page({ state: transport === 'iphone' ? 'connected' : 'off',
      android: transport === 'phone', privacy: 'app' });
    const a = await page({ shared: b.saved });
    const ack = b.hold('options', { phase: 'afterCommit' });
    b.confirmApp();
    await a.reopen();
    a.choose('full');
    await flush();
    assert.equal(a.saved.privacy, 'full');
    await ack();
    assert.ok(!b.notices.some(text => /confirmed/i.test(text)), 'no transient success cue');
    assert.equal(b.el('phonePrivacy').value, 'full');
    assert.equal(b.saved.privacy, 'full');
    assert.equal(b.posts.length, 1);
  });

  test(transport + ' offers a real app-only confirmation even with no selection change', async () => {
    const a = await page({ state: transport === 'iphone' ? 'connected' : 'off',
      android: transport === 'phone', privacy: 'app' });
    const b = await page({ shared: a.saved });
    const held = a.hold('options');
    a.choose('full');
    assert.match(html, /<button[^>]+id="phoneConfirmApp"[^>]*>Confirm app name only<\/button>/);
    assert.equal(b.el('phoneConfirmApp').hidden, false);
    assert.equal(b.el('phoneConfirmApp').disabled, false);
    const before = b.saved.version;
    const save = b.hold('options');
    b.confirmApp();
    assert.match(b.el('phonePrivacyStatus').textContent, /saving/i);
    await save();
    assert.ok(b.saved.version > before);
    assert.match(b.el('phonePrivacyStatus').textContent, /app name only confirmed/i);
    await held();
    assert.equal(b.saved.privacy, 'app');
    assert.equal(b.posts.length, 1);
    assert.equal(b.posts[0].url, '/api/' + transport);
    b.choose('full');
    await flush();
    assert.equal(b.el('phoneConfirmApp').hidden, true);
    assert.doesNotMatch(b.el('phonePrivacyStatus').textContent, /confirmed/i);
  });
}

for (const outcome of ['same value, newer revision', 'failed', 'split', 'switched', 'editing', 'healthy']) {
  test('confirmation waits for both fresh status replies when ' + outcome, async () => {
    const p = await page({ state: 'connected', privacy: 'app' });
    const ack = p.hold('options', { phase: 'afterCommit' });
    p.confirmApp();
    if (outcome === 'same value, newer revision') p.saved.version++;
    const read = p.hold('status', { url: '/api/phone', phase: outcome === 'split' ? 'beforeRead' : 'normal' });
    await ack();
    assert.ok(read.started());
    assert.match(p.el('phonePrivacyStatus').textContent, /checking|saving/i);
    if (outcome === 'split') p.saved.version++;
    if (outcome === 'switched') p.switchTo('B');
    if (outcome === 'editing') p.choose('full');
    await read(outcome !== 'failed');
    await p.reopen();
    assert.equal(p.notices.some(text => /confirmed/i.test(text)), outcome === 'healthy');
    assert.equal(p.saved.privacy, outcome === 'editing' ? 'full' : 'app');
    assert.equal(p.posts.length, outcome === 'editing' ? 2 : 1);
  });
}

test('failed app-only reconfirmation cannot claim success', async () => {
  const p = await page({ privacy: 'app' });
  const failed = p.hold('options');
  p.confirmApp();
  await failed(false);
  await p.reopen();
  assert.doesNotMatch(p.el('phonePrivacyStatus').textContent, /confirmed/i);
  assert.match(p.visibleText(), /save failed/i);
});

test('a later settings revision retires the old confirmation', async () => {
  const p = await page({ privacy: 'app' });
  p.confirmApp();
  await flush();
  await p.reopen();
  assert.match(p.el('phonePrivacyStatus').textContent, /confirmed/i);
  p.saved.version++;
  await p.reopen();
  assert.doesNotMatch(p.el('phonePrivacyStatus').textContent, /confirmed/i);
  assert.equal(p.posts.length, 1);
});

for (const transport of ['phone', 'iphone', 'both']) {
  for (const start of ['app', 'full']) {
    test(transport + ' cannot grant full text during an app-only write starting from ' + start, async () => {
      const a = await page({ android: transport !== 'iphone', state: transport === 'phone' ? 'off' : 'connected',
        privacy: start });
      const b = await page({ shared: a.saved });
      const delayed = a.hold('options');  // hold before the handler writes
      if (start === 'app') a.confirmApp();
      else a.choose('app');
      assert.match(a.el('phonePrivacyStatus').textContent, /saving/i);
      assert.equal(a.el('phonePrivacy').disabled, true);
      a.lateChange('full');
      if (start === 'full') {
        b.choose('app');
        await flush();
      }
      b.confirmApp();
      await flush();
      assert.match(b.el('phonePrivacyStatus').textContent, /app name only confirmed/i);
      assert.equal(a.saved.privacy, 'app');
      await delayed();
      await a.reopen();
      assert.equal(a.saved.privacy, 'app', 'no older choice can inherit the delayed write’s authority');
      assert.equal(a.el('phonePrivacy').value, 'app');
      a.choose('full');  // a fresh explicit choice on the current revision still works
      await flush();
      assert.equal(a.saved.privacy, 'full');
      a.choose('app');
      await flush();
      assert.equal(a.saved.privacy, 'app');
    });
  }
}

test('a late change event cannot queue full while app-only is being saved', async () => {
  const p = await page({ privacy: 'app' });
  const delayed = p.hold('options');
  p.confirmApp();
  p.lateChange('full');
  await delayed();
  assert.deepEqual(p.posts.map(r => r.privacy), ['app']);
  assert.equal(p.saved.privacy, 'app');
});

for (const action of ['remove_listed', 'pair_unlisted']) {
  test(action + ' carries the displayed attempt and list even after the helper moves on', async () => {
    const attempt = 'a'.repeat(32), list_id = 'b'.repeat(32);
    const p = await page({ state: 'pair_conflict', attempt, list_id, old: [{ address }] });
    Object.assign(p.saved.iphone, { attempt: 'c'.repeat(32), list_id: 'd'.repeat(32) });
    p.click(action);
    await flush();
    assert.deepEqual(p.posts, [{ url: '/api/iphone', device: 'A', action, attempt, list_id,
      ...(action === 'remove_listed' ? { address } : {}) }]);
  });
}

test('a legacy conflict list offers no unbound removal or bypass', async () => {
  const p = await page({ state: 'pair_conflict', attempt: 'a'.repeat(32), old: [{ address }] });
  for (const action of ['removeold', 'pairanyway', 'remove_listed', 'pair_unlisted']) p.click(action);
  await flush();
  assert.deepEqual(p.posts, []);
  assert.match(p.el('iphoneStatus').textContent, /restart/i);
});

for (const state of ['pair_conflict', 'pair_open', 'pair_wait']) {
  test('Cancel identifies the rendered pairing attempt in ' + state, async () => {
    const attempt = 'a'.repeat(32);
    const p = await page({ state, attempt });
    p.saved.iphone.attempt = 'b'.repeat(32);  // changed elsewhere since render
    p.click('cancel_attempt');
    await flush();
    assert.deepEqual(p.posts, [{ url: '/api/iphone', device: 'A', action: 'cancel_attempt', attempt }]);
  });
}

test('a legacy or invalid pairing status cannot send an unbound Cancel', async () => {
  for (const attempt of [undefined, '', 'invalid']) {
    const p = await page({ state: 'pair_open', attempt });
    p.click('cancel');
    p.click('cancel_attempt');
    await flush();
    assert.deepEqual(p.posts, []);
  }
});

test('manual removal instructions stay visible when shared settings also fail', async () => {
  const p = await page({ state: 'off', privacy: 'app', privacyUnavailable: true,
    error: 'Remove the iPhone in Bluetooth settings now.' });
  assert.match(p.visibleText(), /Bluetooth settings/);
  assert.match(p.visibleText(), /shared setting/);
  assert.equal(p.el('phonePrivacy').disabled, true);
});

test('interrupted pairing offers a fresh pairing without blaming storage', async () => {
  const p = await page({ state: 'pair_failed', reason: 'interrupted', start_pairing_id: 'd'.repeat(32) });
  assert.match(p.el('iphoneStatus').textContent, /cancelled/i);
  assert.doesNotMatch(p.el('iphoneStatus').textContent, /storage/i);
  assert.match(p.el('iphoneButtons').innerHTML, /data-iphone-action="start_pairing"/);
});

for (const [action, state, reason] of [
  ['start_pairing', 'unpaired'], ['start_pairing', 'connecting'], ['start_pairing', 'needs_repair'],
  ['retry_connection', 'needs_repair'], ['retry_connection', 'no_bluetooth'], ['power_on_adapter', 'no_bluetooth', 'powered_off'],
]) {
  test(action + ' uses the rendered ' + state + ' request and phone', async () => {
    const target = state === 'unpaired' || state === 'no_bluetooth' ? undefined : address;
    const action_id = 'd'.repeat(32);
    const p = await page({ state, reason, address: target, [action + '_id']: action_id });
    Object.assign(p.saved.iphone, { address: '02:00:00:00:00:02', [action + '_id']: 'e'.repeat(32) });
    p.click(action);
    await flush();
    assert.deepEqual(p.posts, [{ url: '/api/iphone', device: 'A', action, action_id, ...(target ? { address } : {}) }]);
  });
}

test('an older helper cannot offer an unbound recovery action', async () => {
  for (const [state, reason] of [['unpaired'], ['needs_repair'], ['no_bluetooth', 'powered_off']]) {
    const p = await page({ state, reason });
    for (const action of ['start_pairing', 'retry_connection', 'power_on_adapter']) p.click(action);
    await flush();
    assert.deepEqual(p.posts, []);
    assert.match(p.el('iphoneButtons').innerHTML, /restart the Frame/);
  }
});

test('a lost enable reply keeps the queued choice until iPhone status confirms activation', async () => {
  const p = await page({ state: 'off' });
  const enable = p.hold('enable', { phase: 'afterCommit' });
  p.click('enable');
  assert.equal(p.saved.iphone.enabled, true);
  p.choose('app');
  const iphone = p.hold('status', { url: '/api/iphone' });
  await enable(false);
  if (!iphone.started()) await p.reopen();
  // Only the disabled Android card has replied. Do not imply app-only took effect.
  const falseConfirmation = p.saved.privacy === 'full' && p.el('phonePrivacy').value === 'app'
    && !p.el('phonePrivacyStatus').textContent;
  await iphone();
  await p.reopen();
  assert.equal(falseConfirmation, false);
  assert.equal(p.saved.privacy, 'app');
  assert.equal(p.el('phonePrivacy').value, 'app');
  assert.equal(p.saved.phone.enabled, false);
  assert.deepEqual(p.posts.map(r => [r.device, r.action, r.privacy]),
    [['A', 'enable', 'app'], ['A', 'options', 'app']]);
});

test('an unsuccessful enable cannot retry activation or turn on another transport', async () => {
  const p = await page({ state: 'off' });
  const enable = p.hold('enable');
  p.click('enable');
  p.choose('app');
  await enable(false);
  await p.reopen();
  assert.equal(p.saved.iphone.enabled || p.saved.phone.enabled, false);
  assert.deepEqual(p.posts.map(r => r.action), ['enable']);
});

test('a lost enable cannot move its pending privacy write to a different headset', async () => {
  const p = await page({ state: 'off' });
  const enable = p.hold('enable', { phase: 'afterCommit' });
  p.click('enable');
  p.choose('app');
  const iphone = p.hold('status', { url: '/api/iphone' });
  await enable(false);
  if (!iphone.started()) await p.reopen();
  p.switchTo('B');
  p.saved.privacy = 'full';  // headset B's own preference
  await iphone();
  await p.reopen();
  assert.deepEqual(p.posts.map(r => [r.device, r.action]), [['A', 'enable']]);
  assert.equal(p.el('phonePrivacy').value, 'full');
});

for (const older of ['phone', 'iphone']) {
  test('a stale ' + older + ' snapshot cannot hide a second window saving full in the same poll', async () => {
    const a = await page({ privacy: 'app', state: 'connected' });
    const b = await page({ shared: a.saved });
    const newer = older === 'phone' ? 'iphone' : 'phone';
    const oldReply = a.hold('status', { url: '/api/' + older });
    const newRead = a.hold('status', { url: '/api/' + newer, phase: 'beforeRead' });
    await a.reopen();
    b.choose('full');
    await flush();
    assert.equal(a.saved.privacy, 'full');
    await newRead();
    const stillConfirmed = a.el('phonePrivacy').value === 'app' && !a.el('phonePrivacyStatus').textContent;
    await oldReply();
    assert.equal(stillConfirmed, false, 'the fresh full reply already invalidates app-only');
    if (a.el('phonePrivacy').value === 'app') {
      assert.ok(a.el('phonePrivacyStatus').textContent, 'conflicting snapshots cannot silently confirm app-only');
    }
    await a.reopen();
    assert.equal(a.el('phonePrivacy').value, 'full');
    assert.equal(b.el('phonePrivacy').value, 'full');
    assert.deepEqual(a.posts, [], 'the reading window never writes back its old choice');
    assert.deepEqual(b.posts.map(r => [r.action, r.privacy]), [['options', 'full']]);
  });
}

for (const adding of ['phone', 'iphone']) {
  test('an interrupted first ' + adding + ' activation warns if the queued restriction did not stick', async () => {
    const a = await page({ state: 'off', privacy: 'full' });
    const reply = a.hold('enable', { phase: 'afterCommit' });
    a.click('enable', adding);
    const other = await page({ shared: a.saved });
    other.choose('full');
    await flush();
    a.choose('app');
    a.switchTo('B');
    a.card.reset();
    await reply();
    assert.doesNotMatch(a.visibleText(), /couldn’t verify/i);
    a.switchTo('A');
    await a.reopen();
    assert.equal(a.el('phonePrivacy').value, 'full');
    assert.match(a.visibleText(), /couldn’t verify/i);
    assert.deepEqual(a.posts.map(r => [r.device, r.action]), [['A', 'enable']]);
    a.choose('app');
    await flush();
    assert.equal(a.saved.privacy, 'app');
    assert.doesNotMatch(a.visibleText(), /couldn’t verify/i);
  });

  for (const outcome of ['failed', 'competing', 'success']) {
    for (const switched of [false, true]) {
      test('adding ' + adding + ' keeps Show unavailable during ' + outcome + (switched ? ' with switch' : ''), async () => {
        const a = await page({ android: adding === 'iphone', state: adding === 'phone' ? 'connected' : 'off' });
        const reply = a.hold('enable', { phase: outcome === 'failed' ? 'normal' : 'afterCommit' });
        a.click('enable', adding);
        if (outcome === 'competing') {
          const other = await page({ shared: a.saved });
          other.choose('full');
          await flush();
          assert.equal(a.saved.privacy, 'full');
        }
        assert.equal(a.el('phonePrivacy').disabled, true);
        a.lateChange('app');
        assert.equal(a.el('phonePrivacy').value, 'full');
        assert.doesNotMatch(a.el('phonePrivacyStatus').textContent, /saving|confirmed/i);
        if (switched) {
          a.switchTo('B');
          a.card.reset();
          await a.reopen();
        }
        await reply(outcome !== 'failed');
        if (switched) a.switchTo('A');
        await a.reopen();
        const expected = outcome === 'success' && switched ? 'app' : 'full';
        assert.equal(a.saved.privacy, expected);
        assert.equal(a.saved[adding].enabled, outcome !== 'failed');
        assert.equal(a.el('phonePrivacy').disabled, false);
        assert.equal(a.el('phonePrivacy').value, expected);
        if (outcome === 'failed' && !switched) assert.match(a.visibleText(), /save failed/i);
        if (expected === 'full') a.choose('app');
        await flush();
        a.confirmApp();
        await flush();
        assert.match(a.el('phonePrivacyStatus').textContent, /app name only confirmed/i);
        assert.equal(a.saved.privacy, 'app');
        assert.ok(a.posts.every(r => r.device === 'A'));
        assert.equal(a.posts.filter(r => r.action === 'enable').length, 1);
      });
    }
  }
}

for (const action of ['test', 'retry_connection']) {
  for (const switched of [true, false]) {
    test('Show waits for ' + action + (switched ? ' across A to B and back' : ' and accepts edits once it finishes'), async () => {
      const p = await page({ android: action === 'test', retry_connection_id: 'd'.repeat(32) });
      const finish = p.hold(action, { phase: 'afterCommit' });
      p.click(action);
      assert.equal(p.el('phonePrivacy').disabled, true);
      assert.equal(p.el('phonePrivacy').value, 'full');
      assert.doesNotMatch(p.el('phonePrivacyStatus').textContent, /saving|confirmed/i);
      if (switched) {
        p.switchTo('B');
        p.card.reset();
        await p.reopen();
      }
      await finish();
      if (switched) {
        p.switchTo('A');
        await p.reopen();
      }
      assert.equal(p.saved.privacy, 'full');
      assert.equal(p.el('phonePrivacy').disabled, false);
      p.choose('app');
      await flush();
      assert.equal(p.saved.privacy, 'app');
      assert.deepEqual(p.posts.map(r => [r.device, r.action]), [['A', action], ['A', 'options']]);
      assert.ok(!p.notices.some(text => /confirmed/i.test(text)));
    });
  }
}

for (const [action, state] of [['forget', 'connected'], ['start_pairing', 'unpaired'], ['cancel_attempt', 'pair_open'],
  ['closeapp', 'connected'], ['disable', 'connected']]) {
  test('Show recovers without hiding a failed ' + action, async () => {
    const p = await page({ android: action === 'closeapp', state, attempt: 'c'.repeat(32), start_pairing_id: 'd'.repeat(32) });
    const finish = p.hold(action);
    p.click(action);
    assert.equal(p.el('phonePrivacy').disabled, true);
    await finish(false);
    assert.match(p.visibleText(), /save failed/i);
    assert.equal(p.el('phonePrivacy').disabled, false);
    assert.equal(p.el('phonePrivacy').value, 'full');
    assert.equal(p.posts.length, 1);
  });
}

for (const action of ['enable', 'options']) {
  test('latest app-only choice survives delayed ' + action + ' with Android off', async () => {
    const p = await page({ state: action === 'enable' ? 'off' : 'connected',
      privacy: action === 'options' ? 'app' : 'full' });
    const finish = p.hold(action);
    if (action === 'options') p.choose('full');
    else p.click(action);
    p.choose('app');
    assert.equal(p.posts.length, action === 'options' ? 2 : 1,
      'only an in-flight full-text grant can be superseded immediately');
    await finish();
    await p.reopen();
    assert.equal(p.saved.privacy, 'app');
    assert.equal(p.el('phonePrivacy').value, 'app');
    assert.equal(p.saved.phone.enabled, false);
    assert.deepEqual(p.posts.map(r => [r.device, r.action]), [['A', action], ['A', 'options']]);
  });
}

test('app-only is visibly pending or the confirmed setting stays selected until saved', async () => {
  const p = await page();
  const finish = p.hold('options');
  p.choose('app');
  await flush();
  assert.equal(p.saved.privacy, 'full');
  if (p.el('phonePrivacy').value === 'app') assert.match(p.visibleText(), /saving|pending|not yet saved/i);
  await finish();
  assert.equal(p.saved.privacy, 'app');
  assert.equal(p.el('phonePrivacy').value, 'app');
});

test('a failed save cannot look like confirmed app-only after polling', async () => {
  const p = await page();
  const finish = p.hold('options');
  p.choose('app');
  await finish(false);
  await p.reopen();
  assert.equal(p.saved.privacy, 'full');
  assert.equal(p.el('phonePrivacy').value, 'full');
  assert.ok(['phoneError', 'iphoneError'].some(id => !p.el(id).hidden && p.el(id).textContent));
});

for (const android of [true, false]) {
  test('app-only reaches A before switching while a full reply is held, Android on: ' + android, async () => {
    const p = await page({ android, state: 'connected', privacy: 'app' });
    const full = p.hold('options', { phase: 'afterCommit' });
    p.choose('full');
    assert.equal(p.saved.privacy, 'full');
    p.choose('app');
    p.switchTo('B');
    p.card.reset();
    await full();
    p.switchTo('A');
    await p.reopen();
    assert.deepEqual(p.posts.map(r => [r.device, r.privacy]), [['A', 'full'], ['A', 'app']]);
    assert.equal(p.saved.privacy, 'app');
    assert.equal(p.el('phonePrivacy').value, 'app');
    assert.ok(!p.notices.some(text => /confirmed/i.test(text)));
  });
}

test('failed restriction stays visible on A after switching away during a full save', async () => {
  const p = await page({ state: 'connected', privacy: 'app' });
  const full = p.hold('options', { phase: 'afterCommit' });
  p.choose('full');
  const restrict = p.hold('options');
  p.choose('app');
  assert.match(p.el('phonePrivacyStatus').textContent, /saving/i);
  p.switchTo('B');
  p.card.reset();
  await restrict(false);
  await full();
  assert.doesNotMatch(p.visibleText(), /couldn’t verify|save failed/i);
  p.switchTo('A');
  await p.reopen();
  assert.equal(p.saved.privacy, 'full');
  assert.equal(p.el('phonePrivacy').value, 'full');
  assert.match(p.visibleText(), /couldn’t verify|save failed/i);
  assert.equal(p.posts.length, 2, 'never replay against either headset');
  assert.ok(!p.notices.some(text => /confirmed/i.test(text)));
});

test('returning to the old app revision cannot verify an interrupted restriction', async () => {
  const p = await page({ state: 'connected', privacy: 'app' });
  const full = p.hold('options');
  p.choose('full');
  const restrict = p.hold('options');
  p.choose('app');
  p.switchTo('B');
  p.card.reset();
  p.switchTo('A');
  await p.reopen();  // neither request has committed
  await restrict(false);
  await full();
  await p.reopen();
  assert.equal(p.saved.privacy, 'full');
  assert.match(p.visibleText(), /couldn’t verify/i);
  p.choose('app');
  await flush();
  assert.equal(p.saved.privacy, 'app');
  assert.doesNotMatch(p.visibleText(), /couldn’t verify/i);
});

test('a change event arriving after Show is disabled cannot queue a write or claim a save', async () => {
  const p = await page({ retry_connection_id: 'd'.repeat(32) });
  const finish = p.hold('retry_connection');
  p.click('retry_connection');
  p.lateChange('app');
  assert.equal(p.el('phonePrivacy').value, 'full');
  assert.doesNotMatch(p.el('phonePrivacyStatus').textContent, /saving|confirmed/i);
  p.switchTo('B');
  await finish();
  await p.reopen();
  assert.deepEqual(p.posts.map(r => [r.device, r.action]), [['A', 'retry_connection']]);
  assert.equal(p.el('phonePrivacy').value, 'full');
});

test('both cards on issue one save and an older status cannot roll it back', async () => {
  const p = await page({ android: true });
  const finish = p.hold('status');
  await p.reopen();
  p.choose('app');
  await flush();
  await finish();
  assert.deepEqual(p.posts.map(r => [r.action, r.privacy]), [['options', 'app']]);
  assert.equal(p.saved.privacy, 'app');
  assert.equal(p.el('phonePrivacy').value, 'app');
});

test('both off keep the choice local until explicit enable', async () => {
  const p = await page({ state: 'off' });
  p.choose('app');
  await p.reopen();
  assert.deepEqual(p.posts, []);
  p.click('enable');
  await flush();
  assert.deepEqual(p.posts, [{ url: '/api/iphone', device: 'A', action: 'enable', privacy: 'app',
    privacyRevision: '1'.padStart(32, '0') }]);
  assert.equal(p.saved.phone.enabled, false);
});

for (const destination of ['B', 'A']) {
  test('old controls cannot act before the next phone poll after switching to B' +
       (destination === 'A' ? ' and back' : ''), async () => {
    const p = await page({ state: 'connected', android: true });
    assert.match(p.el('iphoneButtons').innerHTML, /"forget"/);
    assert.match(p.el('phoneRequests').innerHTML, /"closeapp"/);
    p.switchTo('B');
    if (destination === 'A') p.switchTo('A');
    p.click('forget');
    p.click('closeapp');
    await flush();
    assert.deepEqual(p.posts, []);
    await p.reopen();
    p.click('forget');
    await flush();
    p.click('closeapp');
    await flush();
    assert.deepEqual(p.posts.map(r => [r.device, r.action]), [[destination, 'forget'], [destination, 'closeapp']]);
  });
}

test('Forget names the displayed phone', async () => {
  const p = await page({ state: 'connected' });
  p.click('forget');
  await flush();
  assert.deepEqual(p.posts, [{ url: '/api/iphone', device: 'A', action: 'forget', address }]);
});

test('a connection switch clears both cards before the next poll', async () => {
  const p = await page({ state: 'connected', android: true });
  const f = require('./workspace_fixture.cjs').workspaceFixture();
  f.context.window.framePhoneCard = p.card;
  Object.assign(f.connUI.link, { device: 'A', phase: 'connected', s: { phase: 'connected' } });
  try {
    f.connUI.onConnection({ phase: 'connected', device: { id: 'B', name: 'B' }, devices_rev: 1, now: 0 });
    assert.equal(p.el('iphoneButtons').innerHTML, '');
    assert.equal(p.el('phoneRequests').innerHTML, '');
    assert.equal(p.el('phonePrivacy').disabled, true);
    assert.equal(p.el('iphoneToggle').disabled, true);
    assert.equal(p.el('phoneToggle').disabled, true);
  } finally {
    f.connUI.destroy();
  }
});

test('failed removal explains the remaining bond and offers a targeted retry', async () => {
  const p = await page({ state: 'forget_failed' });
  assert.match(p.el('iphoneStatus').textContent, /stopped.*remove.*Bluetooth settings/);
  p.click('forget');
  await flush();
  assert.deepEqual(p.posts, [{ url: '/api/iphone', device: 'A', action: 'forget', address }]);
});

test('confirmation names the prompt as well as its six digits', async () => {
  const prompt = '0123456789abcdef0123456789abcdef';
  const p = await page({ state: 'pair_confirm', prompt, code: '012345' });
  p.click('confirm');
  await flush();
  assert.deepEqual(p.posts, [{ url: '/api/iphone', device: 'A', action: 'confirm', prompt, code: '012345' }]);
});
