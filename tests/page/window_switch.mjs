import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import vm from 'node:vm';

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
const sockets = [], sent = [], handlers = {}, elements = {};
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
  send(data) { sent.push(JSON.parse(data)); }
  close() { this.readyState = 3; this.onclose(); }
}
let finishJPEG;
const viewer = vm.createContext({
  Blob, createImageBitmap: () => new Promise(resolve => { finishJPEG = resolve; }),
  URLSearchParams, location: {host: 'fixture.invalid', search: '?host=windows&src=display:all&t=once&codec=jpeg'},
  document: {getElementById: id => elements[id] ??= element(), createElement: element},
  window: {}, WebSocket: Socket, performance: {now: () => 10},
  requestAnimationFrame() {}, setTimeout() {}, clearTimeout() {}, setInterval() {}, clearInterval() {},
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
