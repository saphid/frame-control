// Node side of bench_gallery.py. Time assignment of real Blob URLs, excluding decode and paint.
const assert = require('node:assert/strict');
const { resolveObjectURL } = require('node:buffer');
const capture = require(process.argv[2] + '/ui/capture-ui.js');
const origin = 'http://127.0.0.1:' + process.argv[3];
const request = (path, options) => fetch(origin + path, options);
const headers = { 'X-Frame-UI': '1', 'X-Frame-Device': 'gallery-fixture' };
const api = async path => (await request(path, { headers })).json();
const ms = () => performance.now();

async function trial(n, delay, kind, sample) {
  let images, start, first, twelfth;
  const grid = {
    set innerHTML(html) {
      images = Array.from(html.matchAll(/data-shot="(\d+)"/g), m => ({
        dataset: { shot: m[1] },
        get src() { return this.url; },
        set src(v) {
          this.url = v;
          if (m[1] === '0') first = ms() - start;
          if (m[1] === '11') twelfth = ms() - start;
        },
      }));
    },
  };
  const doc = {
    querySelectorAll(q) {
      if (!q.includes('[data-shot]')) return images.filter(i => i.dataset.failed);
      return images.filter(i => !i.src && (!q.includes('data-failed') || !i.dataset.failed));
    },
  };
  const ui = capture.mount({
    window: { connDevice: 'gallery-fixture' }, document: doc, $: id => id === 'shotGrid' ? grid : null,
    api, fetch: request, bind: false, startPolling: false,
  });
  for (const phase of ['cold', 'quiet', 'manual']) {
    await api(phase === 'cold' ? '/api/start?' + new URLSearchParams({n, delay, kind}) : '/api/warm');
    first = twelfth = null;
    const t = process.cpuUsage();
    start = ms();
    await ui.loadShots(phase === 'quiet');
    const list = ms() - start;
    while (images.some(i => !i.src && !i.dataset.failed)) {
      if (ms() - start > 60000) throw Error('stalled');
      await new Promise(r => setTimeout(r, 1));
    }
    const wall = ms() - start, used = process.cpuUsage(t);
    const stats = await api('/api/stats');
    assert.equal(stats.active, 0);
    assert.equal(stats.peak, 1);
    assert.equal(images.length, n);
    const missing = images.filter(i => i.dataset.failed).length;
    const batch = ui.shots.batch === 32;
    assert.equal(missing, kind === 'loss' && !batch && phase !== 'manual' ? 1 : 0);
    for (const [i, img] of images.entries()) {
      if (!img.src) continue;
      const blob = resolveObjectURL(img.src);
      assert.equal(blob.type, i % 2 ? 'image/png' : 'image/jpeg');
      const bytes = Buffer.alloc(8192 + i % 17, i % 256);
      const expected = kind === 'fallback' && i === 2 ? Buffer.concat([bytes, Buffer.from('full')]) : bytes;
      assert.deepEqual(Buffer.from(await blob.arrayBuffer()), expected);
    }
    const cpu = stats.serverCpu + (used.user + used.system) / 1000;
    console.log(JSON.stringify({batch, n, delay, kind, sample, phase, list, first, twelfth, wall, cpu, missing, ...stats}));
  }
  const urls = images.map(i => i.src);
  ui.resetShots();
  ui.destroy();
  await Promise.resolve();
  for (const url of urls) assert.equal(resolveObjectURL(url), undefined);
}

(async () => {
  const cases = [[1,0], [12,0], [12,15], [120,0], [120,15], [24,50,'loss'],
    [24,15,'fallback'], [120,15,'slow'], [120,0,'cpu'], [500,0]];
  for (let sample = 1; sample <= Number(process.argv[4] || 5); sample++)
    for (const [n, delay, kind = 'ok'] of cases) await trial(n, delay, kind, sample);
})().catch(e => { console.error(e); process.exitCode = 1; });
