// The live view, screenshots and Steam's shots name the headset the page is on, and the page drops one that arrives after
// a switch. The page's own capture code, with a minimal DOM and no network.
const test = require('node:test');
const assert = require('node:assert/strict');
const CaptureUI = require('../ui/capture-ui.js');
const { workspaceFixture } = require('./workspace_fixture.cjs');

const settle = () => new Promise(resolve => setTimeout(resolve, 20));

test('requests for pictures and live video name the headset on the page', async () => {
  for (const [device, named] of [['A', 'A'], [null, undefined]]) {
    const { el, context } = workspaceFixture(), sent = [];
    const win = Object.assign(context.window, { connDevice: device });
    el('canvas').getContext = () => ({ clearRect() {} });
    win.VideoDecoder = class { constructor() { this.state = 'unconfigured'; } close() {} };
    const ui = CaptureUI.mount({ window: win, document: context.document, $: el, HOST: {}, UI_KEY: 'key', bind: false, startPolling: false,
      shared: {}, log() {}, toast() {}, api: async () => ({}), esc: String,
      fetch: async (path, options) => {
        sent.push([path.split('?')[0], options.headers['X-Frame-UI'], options.headers['X-Frame-Device']]);
        return { ok: false, status: 503, json: async () => ({ error: 'test' }) };
      } });
    await ui.capture();
    await assert.rejects(ui.shotBlob('1/620/a.jpg', true), /test/);
    await assert.rejects(ui.startVideo(), /test/);
    assert.deepEqual(sent, ['/api/screenshot', '/api/shots/image', '/api/stream'].map(path => [path, 'key', named]));
    ui.destroy();
  }
});

test('a picture that arrives after a switch is dropped, and names the headset its panel came from', async () => {
  for (const switched of [false, true]) {
    const { el, context } = workspaceFixture(), asked = [], waiting = [];
    const win = Object.assign(context.window, { connDevice: 'A' });
    const ink = new Proxy({}, { get: (_, key) => key === 'getImageData' ? () => ({ data: [] }) : () => {} });
    el('canvas').getContext = () => ink;
    const Image = class { set src(url) { this.url = url; this.naturalWidth = this.naturalHeight = 2; setImmediate(() => this.onload()); } };
    const URL = { createObjectURL: blob => 'blob:' + blob, revokeObjectURL() {} };
    const image = { dataset: { shot: '0' } };
    context.document.querySelectorAll = selector => selector.includes('img[data-shot]') && !image.src ? [image] : [];
    const ui = CaptureUI.mount({ window: win, document: context.document, $: el, HOST: {}, UI_KEY: 'key', bind: false, startPolling: false,
      shared: {}, log() {}, toast() {}, esc: String, hooks: { getTabDirty: () => null }, Image, URL,
      api: path => new Promise(resolve => waiting.push(() => resolve(path === '/api/panels'
        ? { panels: [{ window: 7, display: ':1', name: 'Panel A' }], focus: 7, focus_display: ':1' }
        : { shots: [{ id: '1/620/a.jpg', time: 1, file: 'a.jpg', appid: '620' }], folder: '' }))),
      fetch: (path, options) => new Promise(resolve => {
        asked.push([path.split('?')[0], options.headers['X-Frame-Device']]);
        waiting.push(() => resolve({ ok: true, headers: { get: () => 'panel' }, blob: async () => path }));
      }) });
    const answer = async () => { waiting.splice(0).forEach(reply => reply()); await settle(); };
    // What onConnection does for another headset.
    const change = () => { if (switched) { win.connDevice = 'B'; ui.clearViewerState(); ui.resetShots(); } };

    ui.view = 'flat';
    const taken = ui.capture();
    if (switched) win.connDevice = 'B';   // the page switched while the list of A's windows was on its way
    await answer();
    assert.deepEqual(asked.splice(0), [['/api/screenshot', 'A']]);
    change();
    await answer();
    await taken;
    assert.equal(ui.lastImg === null, switched, 'the viewer only shows a picture of the headset the page is on');

    win.connDevice = 'A';
    const list = ui.readShots(false);
    await answer();                        // the list, then the first thumbnail is asked for
    assert.deepEqual(asked.splice(0), [['/api/shots/image', 'A']]);
    change();
    await answer();
    await list;
    assert.equal(image.src === undefined, switched, 'nor does the grid');
    ui.destroy();
  }
});
