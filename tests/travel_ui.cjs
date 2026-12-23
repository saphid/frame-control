// Travel mode card: the real page module with a minimal DOM; no network or headset.
const test = require('node:test');
const assert = require('node:assert/strict');
const T = require('../ui/travel-ui.js');
const control = require('../ui/control-center.js');
const { workspaceFixture, html, ConnectionUI } = require('./workspace_fixture.cjs');

test('Control Center finds the Tools shortcut by travel terms', () => {
  const card = control.catalog.find(item => item.id === 'travel');
  for (const term of ['plane', 'train', 'moving vehicle', 'travel mode']) {
    assert.ok(control.matches(card, term, 'all'), term);
  }
  assert.equal(card.links[0][0], '#travel');
});

test('status text and the one button follow the headset state', () => {
  assert.deepEqual([T.describe(null).busy, T.describe(null).text], [true, 'Checking travel mode…']);
  const off = T.describe({on:false, live:false});
  assert.equal(off.text, 'Off. Normal room tracking.');
  assert.deepEqual([off.button, off.next, off.on], ['Turn travel mode on', 'on', false]);
  const on = T.describe({on:true, live:true, worker:true});
  assert.match(on.text, /^On\. Tracking is set for a moving plane, train or car/);
  assert.deepEqual([on.button, on.next, on.on], ['Turn travel mode off', 'off', true]);
  assert.match(T.describe({on:true, live:false}).text, /switched it off after the headset slept; putting it back/);
  const headset = T.describe({on:false, live:true});
  assert.deepEqual([headset.next, headset.on], ['off', true]);
  assert.match(T.describe({on:false, live:false, note:'The headset restarted, so travel mode is off.'}).text, /restarted/);
  assert.match(T.describe({on:true, live:true, error:'Travel mode is not being kept on.'}).text, /not being kept on/);
  const failed = T.describe({error:'Frame offline'});
  assert.deepEqual([failed.text, failed.next], ['Could not check travel mode: Frame offline', 'status']);
});

function page(replies) {
  const els = {}, calls = [], listeners = {}, messages = [];
  const el = id => els[id] ||= {id, textContent:'', disabled:false, attrs:{}, setAttribute(k, v){this.attrs[k]=v;},
    addEventListener(name, cb){this['on'+name]=cb;}};
  const win = {connDevice:'frame', location:{hash:'#travel'}, setTimeout(fn){this.poll=fn; return 1;}, clearTimeout(){},
    addEventListener(n, cb){listeners[n]=cb;}};
  const devices = [];
  const api = async (path, body, device) => { calls.push([path, body]); devices.push(device); const r = replies.shift(); if (r instanceof Error) throw r; return r; };
  const act = async (label, fn, button) => {  // as the page's: it turns the button it's given off and on again
    if (button) button.disabled = true;
    try { const result = await fn(); messages.push(result.message); return result; }
    catch { return undefined; }
    finally { if (button) button.disabled = false; }
  };
  const ui = T.attach({$: el, api, act, win, doc:{hidden:false, addEventListener(){}}});
  return {ui, el, calls, devices, win, listeners, messages};
}
const settle = () => new Promise(r => setImmediate(r));

test('opening the card checks status; one click turns it on, the next turns it off', async () => {
  const p = page([{on:false, live:false}, {on:true, live:true, worker:true}, {on:false, live:false}]);
  await settle();
  assert.deepEqual(p.calls, [['/api/travel', {action:'status'}]]);
  assert.equal(p.el('travelToggle').textContent, 'Turn travel mode on');
  assert.equal(p.el('travelToggle').disabled, false);
  await p.el('travelToggle').onclick();
  assert.deepEqual(p.calls[1], ['/api/travel', {action:'on'}]);
  assert.match(p.el('travelStatus').textContent, /^On\./);
  assert.equal(p.el('travelToggle').attrs['aria-pressed'], 'true');
  await p.el('travelToggle').onclick();
  assert.deepEqual(p.calls[2], ['/api/travel', {action:'off'}]);
  assert.equal(p.el('travelStatus').textContent, 'Off. Normal room tracking.');
  assert.deepEqual(p.messages, ['Travel mode on', 'Travel mode off']);
});

test('a timer poll during On cannot prevent recovery when the reply is lost', async () => {
  let loseReply;
  const write = new Promise((_, reject) => { loseReply = reject; });
  const off = {on:false, live:false}, on = {on:true, live:true};
  const replies = [off, write, off];
  const p = page(replies);
  await settle();
  const button = p.el('travelToggle');
  const click = button.onclick();
  await p.win.poll();  // the headset still reports Off until the write lands
  const pending = button.disabled;
  replies.splice(0, replies.length, on);
  loseReply(new Error('lost reply after apply'));
  await click;
  assert.match(p.el('travelStatus').textContent, /^On\./);
  assert.equal(button.textContent, 'Turn travel mode off');
  assert.equal(pending, true);
  assert.deepEqual(p.calls.map(c => c[1].action), ['status', 'on', 'status']);
  replies.push(off);
  await p.win.poll();
  assert.equal(button.textContent, 'Turn travel mode on');
});

test('an unconfirmed off never reports success or offers to turn it back on', async () => {
  const unknown = {on:false, live:null, worker:false, error:'SteamVR is not answering'};
  const p = page([{on:true, live:true}, unknown, unknown, {...unknown, live:true}, {on:false, live:false}]);
  await settle();
  const button = p.el('travelToggle'), status = p.el('travelStatus');
  await button.onclick();
  await settle();
  assert.deepEqual(p.messages, []);
  assert.match(status.textContent, /SteamVR is not answering/);
  assert.doesNotMatch(status.textContent, /Normal room tracking/);
  assert.equal(button.textContent, 'Try again');
  await button.onclick();
  assert.equal(button.textContent, 'Turn travel mode off');
  assert.doesNotMatch(status.textContent, /not from Frame Control/);
  await button.onclick();
  assert.equal(status.textContent, 'Off. Normal room tracking.');
  assert.deepEqual(p.calls.map(c => c[1].action), ['status','off','status','status','off']);
});

test('unknown tracking still lets the user stop the worker', () => {
  const unknown = T.describe({on:true, live:null, error:'SteamVR is not answering'});
  assert.equal(unknown.next, 'off');
  assert.doesNotMatch(unknown.text, /Tracking is set/);
  const live = T.describe({on:false, live:true, note:'The headset restarted, so travel mode is off.'});
  assert.doesNotMatch(live.text, /travel mode is off/);
});

test('an accepted write with the wrong live value rechecks before reporting status', async () => {
  const p = page([{on:false, live:false}, {on:true, live:false}, {on:true, live:true}]);
  await settle();
  await p.el('travelToggle').onclick();
  assert.deepEqual(p.messages, []);
  assert.deepEqual(p.calls.map(c => c[1].action), ['status', 'on', 'status']);
  assert.match(p.el('travelStatus').textContent, /^On\./);
});

test('a failed change re-checks instead of showing a guess; a reply for another headset is dropped', async () => {
  const p = page([{on:false, live:false}, new Error('SteamVR refused'), {on:false, live:false}]);
  await settle();
  await p.el('travelToggle').onclick();
  await settle();
  assert.deepEqual(p.calls.map(c => c[1].action), ['status', 'on', 'status']);
  assert.equal(p.el('travelStatus').textContent, 'Off. Normal room tracking.');
  let reply;
  const q = page([new Promise(r => { reply = r; })]);
  q.win.connDevice = 'other';  // the user switched headsets while the check was in flight
  reply({on:true, live:true});
  await settle();
  assert.equal(q.el('travelStatus').textContent, '');
});

const held = () => { let answer, fail; const promise = new Promise((done, no) => { answer = done; fail = no; }); return {promise, answer, fail}; };
const card = p => [p.el('travelStatus').textContent, p.el('travelToggle').textContent, p.el('travelToggle').disabled];
const OFF = {on:false, live:false}, ON = {on:true, live:true};
// As the page does it: the switch, and then the new headset's connection.
const switchTo = (p, id) => { p.win.connDevice = id; p.ui.forget(); };

test('a headset switch clears the card at once, an old reply cannot bring it back, and the new one is read once connected', async () => {
  const late = held(), p = page([ON, late.promise, OFF]);
  await settle();
  assert.match(p.el('travelStatus').textContent, /^On\./);
  p.win.poll();  // a status read for the old headset is still out when the switch happens
  switchTo(p, 'other');
  assert.equal(p.el('travelStatus').textContent, 'Checking travel mode…');
  assert.deepEqual([p.el('travelToggle').disabled, p.el('travelToggle').attrs['aria-pressed']], [true, 'false']);
  late.answer(ON);
  await settle();
  assert.equal(p.el('travelStatus').textContent, 'Checking travel mode…');
  assert.equal(p.calls.length, 2, 'not asked before it is connected');
  p.ui.read();
  p.ui.read();
  await settle();
  p.ui.read();
  assert.equal(p.calls.length, 3, 'asked once');
  assert.deepEqual(card(p), ['Off. Normal room tracking.', 'Turn travel mode on', false]);
});

test('a late reply to a change on the old headset leaves the card of the new one alone', async () => {
  for (const end of ['answer', 'fail']) {
    const change = held(), p = page([OFF, change.promise, new Error('no answer')]);
    await settle();
    const click = p.el('travelToggle').onclick();
    switchTo(p, 'other');
    p.ui.read();
    await settle();
    const before = card(p);
    assert.deepEqual(before, ['Could not check travel mode: no answer', 'Try again', false]);
    change[end](end === 'answer' ? ON : new Error('switched'));
    await click;
    assert.deepEqual(card(p), before);
    assert.equal(p.calls.length, 3);
  }
});

test('a change under way on one headset is not ended by a late reply from another', async () => {
  const first = held(), second = held(), p = page([OFF, first.promise, ON, second.promise]);
  await settle();
  const one = p.el('travelToggle').onclick();
  switchTo(p, 'other');
  p.ui.read();
  await settle();
  const two = p.el('travelToggle').onclick();
  first.fail(new Error('switched'));
  await one;
  assert.equal(p.el('travelToggle').disabled, true);
  await p.el('travelToggle').onclick();
  await p.win.poll();
  assert.deepEqual(p.calls.map((c, i) => [c[1].action, p.devices[i]]), [['status', undefined], ['on', 'frame'], ['status', undefined], ['off', 'other']]);
  second.answer(OFF);
  await two;
  assert.deepEqual(card(p), ['Off. Normal room tracking.', 'Turn travel mode on', false]);
});

test('back on a headset whose change is still under way: the button waits for it, and then shows its result', async () => {
  const change = held(), p = page([OFF, change.promise]);
  await settle();
  const click = p.el('travelToggle').onclick();
  switchTo(p, 'other');
  switchTo(p, 'frame');
  p.ui.read();
  await settle();
  assert.deepEqual([p.calls.length, p.el('travelToggle').disabled], [2, true]);
  change.answer(ON);
  await click;
  assert.deepEqual(card(p).slice(1), ['Turn travel mode off', false]);
});

test('the button acts on the headset it describes, or does nothing', async () => {
  const p = page([{on:true, live:true}, {on:false, live:false}, {on:true, live:true}]);
  await settle();
  p.win.connDevice = 'other';  // the card still describes the first headset when it is clicked
  await p.el('travelToggle').onclick();
  await settle();
  assert.deepEqual(p.calls.map(c => c[1].action), ['status', 'status']);
  assert.equal(p.el('travelToggle').textContent, 'Turn travel mode on');
  await p.el('travelToggle').onclick();
  assert.deepEqual([p.calls[2][1].action, p.devices[2]], ['on', 'other']);
});

test('a switch with the card closed clears it without asking the headset', async () => {
  const p = page([{on:true, live:true}]);
  await settle();
  p.win.location.hash = '#games';
  switchTo(p, 'other');
  p.ui.read();
  await settle();
  assert.equal(p.calls.length, 1);
  assert.equal(p.el('travelStatus').textContent, 'Checking travel mode…');
});

test('the page clears the card at a switch, and has it read once the new headset is connected', () => {
  const f = workspaceFixture(), c = f.context, seen = [];
  const ui = ConnectionUI.mount({document:c.document, window:c.window, location:c.location, $:f.el, esc:c.esc,
    api: async path => path === '/api/devices' ? {devices:[], active:null, networks:[], kinds:{}} :
      {hostname:'Frame', games:[], flatpaks:[], services:{}, os:{}, disk:{}, battery:{}},
    shared:f.shared, startPolling:false, hooks:{forgetHeadsetTools: () => seen.push('forget'), readHeadsetTool: tool => seen.push('read ' + tool)}});
  c.location.hash = '#travel';
  ui.showPage();
  const state = (phase, id, route) => ui.onConnection({phase, device:{id, name:id}, devices_rev:1, route_generation:route, now:route});
  state('connected', 'a', 1);
  state('connected', 'a', 2);  // another address of the same headset
  assert.deepEqual(seen, []);
  state('connecting', 'b', 3);
  assert.deepEqual(seen, ['forget']);
  state('connected', 'b', 3);
  state('connecting', 'b', 3);
  state('connected', 'b', 3);
  assert.deepEqual(seen, ['forget', 'read travel']);
  const part = (from, to) => html.slice(html.indexOf(from), html.indexOf(to, html.indexOf(from)));
  assert.match(part('function forgetHeadsetTools()', '\n}\n'), /window\.frameTravel\?\.forget\(\)/);
  assert.match(part('function readHeadsetTool(', '\n}\n'), /tool === 'travel'\) window\.frameTravel\?\.read\(\)/);
  assert.match(html, /window\.frameTravel = window\.FrameTravelUI\?\.attach\(/);
  ui.destroy();
});
