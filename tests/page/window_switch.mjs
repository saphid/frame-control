import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';
import test from 'node:test';

const root = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
const page = readFileSync(join(root, 'ui', 'mac-view.html'), 'utf8');
const match = page.match(/function windowSwitchEvents\(hostName\) \{[\s\S]*?\n\}/);
assert.ok(match, 'viewer exposes a bounded host-specific switch sequence');
const events = vm.runInNewContext(`(${match[0]})`);
for (const [host, modifier, mod] of [
  ['mac', 'MetaLeft', 'meta'], ['windows', 'AltLeft', 'alt'],
]) {
  const sequence = JSON.parse(JSON.stringify(events(host)));
  assert.deepEqual(sequence.map(x => [x.e, x.code]),
    [['down', modifier], ['down', 'Tab'], ['up', 'Tab'], ['up', modifier]]);
  assert.deepEqual(sequence[1].mods, [mod]);
  assert.deepEqual(sequence[2].mods, [mod]);
}
assert.deepEqual(JSON.parse(JSON.stringify(events('linux'))), []);
assert.match(page, /switchButton\.hidden = !src\.startsWith\("display:"\)/);
console.log('window switch sequences passed');

// Exercise the viewer's reconnect and input handlers with an inert PC.
const sockets = [], sent = [], handlers = {}, elements = {}, timers = new Map();
function runTimer(ms) {
  const callbacks = timers.get(ms) || [];
  timers.delete(ms);
  return Promise.all(callbacks.map(fn => fn()));
}
const element = () => ({
  hidden: true, width: 16, height: 9, children: [],
  addEventListener(name, fn) { this[name] = fn; },
  replaceChildren(...children) { this.children = children; },
  setAttribute(name, value) { this[name] = value; },
  getContext: () => ({drawImage() {}, clearRect() {}}),
  getBoundingClientRect: () => ({left: 0, top: 0, width: 160, height: 90}),
});
class Socket {
  constructor(url) { this.params = new URL(url).searchParams; this.readyState = 1; sockets.push(this); }
  send(data) {
    const message = JSON.parse(data);
    if (message.t !== 'ping') sent.push(message);
  }
  close() { this.readyState = 3; this.onclose(); }
}
let finishJPEG;
const viewer = vm.createContext({
  Blob, createImageBitmap: () => new Promise(resolve => { finishJPEG = resolve; }),
  URLSearchParams, location: {host: 'fixture.invalid', search: '?host=windows&src=display:all&t=once&codec=jpeg'},
  document: {getElementById: id => elements[id] ??= element(), createElement: element},
  window: {}, WebSocket: Socket, performance: {now: () => 10},
  requestAnimationFrame() {}, setTimeout(fn, ms) { timers.set(ms, [...(timers.get(ms) || []), fn]); },
  clearTimeout() {}, setInterval() {}, clearInterval() {},
  addEventListener(name, fn) { handlers[name] = fn; },
});
vm.runInContext(page.match(/<script>([\s\S]*?)<\/script>/)[1], viewer);
await Promise.resolve();
const control = m => sockets.at(-1).onmessage({data: JSON.stringify(m)});
const draw = (w, h) => vm.runInContext(`drawFrame({}, ${w}, ${h}, 1, 0)`, viewer);
const {monitors, c, note} = elements;
control({t: 'hello', r: 'resume'});
control({t: 'info', input: true});
assert.equal(monitors.hidden, true, 'no control without a host offer');
control({t: 'monitors', screens: ['display:4'], active: 'display:4'});
assert.equal(monitors.hidden, true);
control({t: 'monitors', screens: ['display:4', 'display:9'], active: 'display:4'});
draw(1600, 900);
assert.equal(monitors.hidden, false);
assert.deepEqual(monitors.children.map(b => b.textContent), ['Display 1', 'Display 2']);
assert.equal(monitors.children[0].disabled, true);
for (const type of ['pointerdown', 'pointerup', 'wheel', 'keydown']) {
  let stopped = false;
  monitors[type]({stopPropagation() { stopped = true; }});
  assert.ok(stopped, 'picker input stays in the viewer');
}
vm.runInContext('onJPEG(2, [])', viewer);
monitors.children[1].click();
await Promise.resolve();
finishJPEG({width: 1600, height: 900, close() {}});
await Promise.resolve();
assert.equal(sent.at(-1).t, 'release');
assert.equal(sockets.length, 2);
const params = sockets[1].params;
assert.equal(params.get('src'), 'display:all');
assert.equal(params.get('monitor'), 'display:9');
assert.equal(params.get('r'), 'resume');
assert.equal(params.has('t'), false);
const click = x => handlers.pointerdown({target: c, clientX: x, clientY: 45, button: 0, preventDefault() {}});
click(80);
assert.equal(sent.at(-1).t, 'release', 'no input until the new picture arrives');
control({t: 'monitors', screens: ['display:4'], active: 'display:4', fallback: true});
draw(900, 1800);
assert.equal(monitors.hidden, true);
assert.match(note.textContent, /disconnect/i);
assert.equal(note.hidden, false);
click(30);
assert.equal(sent.at(-1).t, 'release', 'letterbox is outside the new display');
click(68.75);
assert.equal(sent.at(-1).x, .25);
assert.equal(sent.at(-1).y, .5);

const key = (down, repeat = false) => handlers[down ? 'keydown' : 'keyup']({
  target: c, code: 'Backspace', key: 'Backspace', repeat, preventDefault() {},
});
const up = () => handlers.pointerup({target: c, clientX: 90, clientY: 45, button: 0});
async function reconnect() {
  const previous = sockets.at(-1);
  sockets.at(-1).close();
  await runTimer(1000);
  assert.notEqual(sockets.at(-1), previous);
  sockets.at(-1).onopen();
  control({t: 'monitors', screens: ['display:9'], active: 'display:9', fallback: true});
}

await test('held input cannot continue on the fallback screen', async () => {
  key(true);
  await reconnect();
  draw(1600, 900);
  sent.length = 0;
  key(true, true); key(false); up();
  assert.deepEqual(sent, []);
  key(true); key(true, true); key(false); click(80); up();
  assert.deepEqual(sent.map(m => m.e), ['down', 'down', 'up', 'down', 'up']);
  assert.equal(sent[1].repeat, true);
  key(true); click(80); handlers.blur();
  sent.length = 0;
  key(true, true); key(false); up();
  assert.deepEqual(sent, []);
});

const press = (code, down, flags = {}) => handlers[down ? 'keydown' : 'keyup']({
  target: c, code, key: code, preventDefault() {}, ...flags,
});
const shift = {shiftKey: true};
function finishShiftEnter() {
  press('Enter', true, shift);
  press('Enter', false, shift);
  press('ShiftLeft', false);
}

for (const before of ['first picture', 'fallback']) {
  await test(`Shift held across ${before} cannot turn Shift+Enter into Enter`, async () => {
    if (before === 'first picture') await reconnect();
    press('ShiftLeft', true, shift);
    if (before === 'fallback') await reconnect();
    draw(1600, 900);
    sent.length = 0;
    finishShiftEnter();
    assert.deepEqual(sent, []);
    press('ShiftLeft', true, shift);
    finishShiftEnter();
    assert.deepEqual(sent.map(m => [m.code, m.e, m.mods]), [
      ['ShiftLeft', 'down', ['shift']], ['Enter', 'down', ['shift']],
      ['Enter', 'up', ['shift']], ['ShiftLeft', 'up', []],
    ]);
  });
}

await test('each reported modifier is required on down, never on release', () => {
  sent.length = 0;
  press('ControlRight', true, {ctrlKey: true});
  press('Enter', true, {ctrlKey: true, altKey: true});
  press('Enter', false, {ctrlKey: true, altKey: true});
  press('ControlRight', false, {altKey: true});
  press('Enter', true, {metaKey: true});
  press('Enter', false, {metaKey: true});
  assert.deepEqual(sent.map(m => [m.code, m.e]), [['ControlRight', 'down'], ['ControlRight', 'up']]);
});

await test('no partial Alt+Tab across the first picture', async () => {
  await reconnect();
  sent.length = 0;
  elements.switchWindow.click();
  draw(1600, 900);
  await runTimer(40); await runTimer(60);
  assert.deepEqual(sent, []);
});

await test('a shortcut cannot finish on a replacement socket', async () => {
  sent.length = 0;
  elements.switchWindow.click();
  const original = sent.splice(0);
  await reconnect();
  draw(1600, 900);
  await runTimer(40); await runTimer(60);
  assert.deepEqual(sent, []);
  assert.deepEqual(original.map(m => m.t), ['switch-window']);
});

await test('delayed benchmark input stays on the originating socket', async () => {
  control({t: 'bench', action: 'click'});
  control({t: 'bench', action: 'type', text: 'x'});
  await reconnect();
  draw(1600, 900);
  sent.length = 0;
  await runTimer(0); await runTimer(30); await runTimer(40);
  assert.deepEqual(sent, []);
});

await test('Stop and refresh survive a gap with only one monitor left', async () => {
  const desktop = readFileSync(join(root, 'ui', 'index.html'), 'utf8');
  const nodes = {}, $ = id => nodes[id] ??= {closest() { return this; }, offsetParent: {}};
  const state = {host: 'windows', enabled: true, available: true, screen: true, streams: [],
    displays: [{src: 'display:all', authorized: true}, {src: 'display:9', name: 'Display 1'}]};
  let refresh;
  const ctx = vm.createContext({$, api: async () => state, location: {hash: '#macview'}, document: {},
    setTimeout(fn) { refresh = fn; }, clearTimeout() { refresh = null; }, esc: x => x});
  vm.runInContext(desktop.slice(desktop.indexOf('let mvSeq = '), desktop.indexOf('$("mvRefresh").onclick')), ctx);
  await ctx.loadMacView();
  const row = $('mvDisplays');
  assert.match(row.innerHTML, /data-mv="stop" data-src="display:all"/);
  assert.match(row.innerHTML, /reconnecting/i);
  state.streams.push({src: 'display:all'});
  refresh(); await new Promise(resolve => setImmediate(resolve));
  assert.match(row.innerHTML, /in the headset/);
  assert.doesNotMatch(row.innerHTML, /reconnecting/i);
  state.streams = []; state.displays.shift();
  await ctx.loadMacView();
  assert.doesNotMatch(row.innerHTML, /display:all/);
  assert.equal(refresh, null);
});
