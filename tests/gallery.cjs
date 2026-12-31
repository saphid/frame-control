// Exercise the real gallery with controlled list, transport and DOM boundaries.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { resolveObjectURL } = require('node:buffer');
const { mount } = require('../ui/capture-ui.js');
const tick = () => new Promise(resolve => setImmediate(resolve));
const bytes = (id, device) => Buffer.from(device + ':' + id);

function packet(data) {
  const headers = { 'Content-Type': 'application/octet-stream', 'Content-Length': data.length };
  return new Response(data, { headers });
}

function batchPacket(ids, device, missing = []) {
  return packet(Buffer.concat(ids.map(id => {
    if (missing.includes(id)) return Buffer.alloc(4);
    const body = bytes(id, device);
    return Buffer.concat([Buffer.from([0, 0, 0, body.length]), body]);
  })));
}

function fixture(n, reply, legacy = false, list) {
  let images, markup, active = 0, peak = 0;
  const win = { connDevice: 'a' }, requests = [], live = new Set();
  const grid = { set innerHTML(html) {
    markup = html;
    images = Array.from(html.matchAll(/data-shot="(\d+)"/g), m => ({dataset: {shot: m[1]}}));
  }};
  const doc = { querySelectorAll(q) {
    return q.includes('[data-shot]') ? images.filter(img => !img.src && (!q.includes(':not([data-failed])') || !img.dataset.failed))
      : images.filter(img => img.dataset.failed);
  }};
  const listing = {
    shots: Array.from({length: n}, (_, i) => ({id: `1/42/20260101120000_${i}.${i % 2 ? 'png' : 'jpg'}`, time: i})),
    ...(legacy ? {} : {thumbBatch: 32, generation: 1, device: 'a'}),
  };
  const ui = mount({
    window: win, document: doc, $: id => id === 'shotGrid' ? grid : null, bind: false, startPolling: false,
    api: list ? (path, body) => list(path, listing, body) : async () => listing,
    URL: {
      createObjectURL(blob) { const url = URL.createObjectURL(blob); live.add(url); return url; },
      revokeObjectURL(url) { assert.ok(live.delete(url)); URL.revokeObjectURL(url); },
    },
    async fetch(path, {headers, signal}) {
      const url = new URL(path, 'http://localhost');
      const ids = url.searchParams.getAll('id'), device = headers['X-Frame-Device'];
      const batch = url.pathname === '/api/shots/thumbs';
      const req = {device, ids, batch, signal, generation: headers['X-Frame-Shot-Generation']};
      requests.push(req);
      peak = Math.max(peak, ++active);
      try {
        const custom = await reply?.(req);
        if (custom) return custom;
        if (!batch) {
          const type = ids[0].endsWith('.png') ? 'image/png' : 'image/jpeg';
          return new Response(bytes(ids[0], device), { headers: { 'Content-Type': type } });
        }
        return batchPacket(ids, device);
      } finally { active--; }
    },
  });
  async function load(quiet = false) {
    await ui.loadShots(quiet);
    await ui.shots.filling;
    assert.equal(ui.shots.filling, null);
  }
  async function verify() {
    for (const [i, img] of images.entries()) {
      const {id} = listing.shots[i], blob = resolveObjectURL(img.src);
      assert.equal(blob.type, id.endsWith('.png') ? 'image/png' : 'image/jpeg');
      assert.deepEqual(Buffer.from(await blob.arrayBuffer()), bytes(id, win.connDevice));
    }
    assert.equal(peak, 1);
    assert.equal(live.size, images.length);
    ui.destroy();
    await tick();
    assert.equal(live.size, 0);
  }
  return {ui, requests, load, verify, listing, win, live, get images() { return images; }, get markup() { return markup; }};
}

test('first preview is independent, then bounded batches, no warm rereads', async () => {
  const f = fixture(68);
  await f.load();
  await f.load(true);
  await f.load();
  assert.deepEqual(f.requests.map(r => r.ids.length), [1, 32, 32, 3]);
  assert.ok(f.requests.every(r => r.device === 'a' && r.generation === '1'));
  await f.verify();
});

test('manual refreshes share a slow preview and queue just one pass over failures', async () => {
  for (const fail of [false, true]) {
    let release;
    const f = fixture(4, () => {
      if (!release) return new Promise(resolve => { release = resolve; });
    });
    await f.ui.loadShots();
    for (let i = 0; i < 3; i++) await f.ui.loadShots();
    await f.ui.loadShots(true);
    assert.equal(f.requests.length, 1);
    assert.equal(f.requests[0].signal.aborted, false);
    release(fail ? new Response('{}', {status: 502}) : undefined);
    await f.ui.shots.filling;
    const ids = f.listing.shots.map(s => s.id);
    assert.deepEqual(f.requests.map(r => r.ids), [ids.slice(0, 1), ids.slice(1), ...(fail ? [[ids[0]]] : [])]);
    await f.verify();
  }
});

test('Save and quiet metadata updates keep the active preview and publish only to the new card', async () => {
  for (const quiet of [false, true]) {
    let release, copies = 0;
    const f = fixture(1, () => {
      if (release) return new Response('{}', {status: 502}); // only a duplicate would fail
      return new Promise(resolve => { release = resolve; });
    }, false, (path, listing, body) => {
      if (path === '/api/shots/save') {
        assert.deepEqual(body.ids, [listing.shots[0].id]);
        listing.shots[0].saved = true;
        return {saved: ++copies};
      }
      return structuredClone(listing);
    });
    await f.ui.loadShots();
    const old = f.images[0];
    assert.match(f.markup, /data-shot-save="0"/);
    if (quiet) {
      f.listing.shots[0].saved = true;
      await f.ui.loadShots(true);
    } else {
      await f.ui.saveShots(f.ui.shots.list);
      await f.ui.shots.loading;
    }
    assert.equal(copies, quiet ? 0 : 1);
    assert.match(f.markup, /On computer/);
    assert.notEqual(f.images[0], old);
    assert.equal(f.requests[0].signal.aborted, false);
    release();
    await f.ui.shots.filling;
    await f.load(true);
    await f.load(true);
    assert.equal(f.requests.length, 1);
    assert.ok(!old.src && !old.dataset.failed);
    await f.verify();
  }
});

test('redrawing labels during a batch retains completed previews and delivers the batch to current cards', async () => {
  let release;
  const f = fixture(36, ({batch}) => {
    if (batch && !release) return new Promise(resolve => { release = resolve; });
  });
  await f.ui.loadShots();
  await tick();
  const old = f.images;
  assert.ok(old[0].src);
  f.listing.shots[9].saved = true;
  await f.ui.loadShots(true);
  assert.equal(f.images[0].src, old[0].src);
  assert.equal(f.requests[1].signal.aborted, false);
  release();
  await f.ui.shots.filling;
  assert.ok(old.slice(1).every(img => !img.src && !img.dataset.failed));
  assert.deepEqual(f.requests.map(r => r.ids.length), [1, 32, 3]);
  await f.verify();
});

test('a broken HTTP 200 list and subsequent polls preserve the working gallery', async () => {
  const html = require('node:fs').readFileSync(require.resolve('../ui/index.html'), 'utf8');
  const source = html.match(/async function api\(path,[\s\S]+?\n\}/)[0];
  let poll = 0, body;
  const api = require('node:vm').runInNewContext(source + '\napi', {
    window: {connDevice: 'a'}, UI_KEY: '1', devGen: 0,
    fetch: async () => {
      if (++poll !== 2) return Response.json(body);
      let started = false;
      return new Response(new ReadableStream({pull(controller) {
        if (started) return controller.error(Error('connection dropped'));
        started = true;
        controller.enqueue(Buffer.from('{'));
      }}));
    },
  });
  const f = fixture(68, () => poll === 3 ? new Response('{}', {status: 502}) : null,
    false, (path, listing) => { body = listing; return api(path); });
  await f.load();
  const images = f.images, urls = images.map(img => img.src), listing = f.ui.shots.list;
  for (let i = 0; i < 3; i++) {
    await f.load(true);
    assert.equal(f.images, images);
    assert.deepEqual(f.images.map(img => img.src), urls);
    assert.equal(f.live.size, 68);
    assert.equal(f.requests.length, 4);
    if (!i) assert.equal(f.ui.shots.list, listing);
  }
  assert.equal(poll, 4);
  await f.verify();
});

test('older server, missing endpoint, truncated frames and connection loss recover serially', async () => {
  for (const mode of ['legacy', 'absent', 'corrupt', 'lost', 'persistent']) {
    let batches = 0;
    const f = fixture(12, ({batch}) => {
      if (!batch) return;
      batches++;
      if (mode === 'absent') return new Response('', {status: 404});
      if (mode === 'corrupt') return packet(Buffer.alloc(44, 255));
      if (mode === 'persistent' || batches === 1) throw Error('disconnected');
    }, mode === 'legacy');
    await f.load();
    assert.equal(batches, mode === 'legacy' ? 0 : mode === 'absent' ? 1 : 2);
    assert.equal(f.requests.filter(r => !r.batch).length, mode === 'lost' ? 1 : 12);
    await f.verify();
  }
});

test('one missing image stays failed until a manual refresh, which reads only that one', async () => {
  let missing = true;
  const f = fixture(3, ({ids, batch, device}) => {
    if (batch) {
      const ok = bytes(ids[1], device), data = Buffer.concat([Buffer.alloc(7), Buffer.from([ok.length]), ok]);
      return packet(data);
    }
    if (missing && ids[0].endsWith('.png')) return new Response('{}', { status: 502 });
  });
  await f.load();
  assert.equal(f.images[1].alt, 'Preview failed');
  assert.equal(f.live.size, 2);
  missing = false;
  await f.load(true);
  assert.equal(f.requests.length, 3);
  await f.load();
  assert.equal(f.requests.length, 4);
  assert.equal(f.requests.at(-1).ids[0], f.listing.shots[1].id);
  await f.verify();
});

// Resolve the original transport even after abort, as a remote read can complete
// after the page has stopped listening. Fail only duplicate reads of its IDs.
async function pendingPreview(batch, { dropDuplicates = true, failList = false } = {}) {
  let release, polls = 0, held;
  const f = fixture(batch ? 5 : 1, req => {
    if (!held && req.batch === batch) {
      held = req;
      return new Promise(resolve => { release = resolve; });
    }
    if (dropDuplicates && held && req.ids.some(id => held.ids.includes(id))) {
      return new Response('{}', {status: 502});
    }
  }, false, (path, listing) => {
    assert.equal(path, '/api/shots');
    if (++polls === 2 && failList) throw Object.assign(Error('lost list'), {status: 502});
    return structuredClone(listing);
  });
  await f.ui.loadShots();
  await tick();
  assert.ok(held);
  const detached = f.images.filter(img => !img.src);
  async function finish(response) {
    release(response);
    await tick();
    await f.ui.shots.filling;
    assert.ok(detached.every(img => !img.src && !img.dataset.failed));
  }
  return {f, held, finish};
}

for (const batch of [false, true]) {
  const kind = batch ? 'batch' : 'single';
  test(`${kind}: arrival of a newer screenshot keeps pending reads for retained IDs`, async () => {
    const {f, held, finish} = await pendingPreview(batch);
    const newer = {id: '1/42/20260101120001_0.png', time: 99};
    f.listing.shots.unshift(newer);
    await f.ui.loadShots(true);
    const aborted = held.signal.aborted;
    await finish();
    await f.load(true);
    await f.load(true);
    assert.deepEqual(f.requests.flatMap(r => r.ids), [...f.listing.shots.slice(1), newer].map(s => s.id));
    assert.equal(aborted, false);
    await f.verify();
  });

  for (const whileDetached of [false, true]) {
    test(`${kind}: failed manual list, preview completes ${whileDetached ? 'before' : 'after'} recovery`, async () => {
      const {f, held, finish} = await pendingPreview(batch, {failList: true});
      await f.ui.loadShots();
      assert.match(f.markup, /lost list/);
      let aborted = held.signal.aborted;
      if (whileDetached) {
        await finish();
        assert.match(f.markup, /lost list/);
      }
      await f.ui.loadShots();
      if (!whileDetached) {
        aborted = held.signal.aborted;
        await finish();
      }
      await f.load(true);
      await f.load(true);
      assert.deepEqual(f.requests.flatMap(r => r.ids), f.listing.shots.map(s => s.id));
      assert.equal(aborted, false);
      await f.verify();
    });
  }

  test(`${kind}: a real preview failure can recover after an interrupted manual list`, async () => {
    const {f, finish} = await pendingPreview(batch, {failList: true, dropDuplicates: false});
    await f.ui.loadShots();
    await finish(new Response('{}', {status: 502}));
    assert.match(f.markup, /lost list/);
    await f.load();
    const reads = f.requests.flatMap(r => r.ids);
    for (const [i, shot] of f.listing.shots.entries()) {
      assert.equal(reads.filter(id => id === shot.id).length, batch && i === 0 ? 1 : 2);
    }
    await f.verify();
  });

  test(`${kind}: recovery after a list error cannot resurrect a superseded read`, async () => {
    for (const change of ['remove', 'generation', 'device']) {
      const {f, held, finish} = await pendingPreview(batch, {failList: true, dropDuplicates: false});
      await f.ui.loadShots();
      assert.match(f.markup, /lost list/);
      const before = f.requests.length;
      if (change === 'remove') f.listing.shots = [];
      if (change === 'generation') f.listing.generation++;
      if (change === 'device') {
        f.ui.resetShots();
        f.win.connDevice = f.listing.device = 'b';
      }
      await f.ui.loadShots();
      await finish();
      assert.ok(held.signal.aborted);
      const fresh = f.requests.slice(before);
      if (change === 'remove') assert.equal(fresh.length, 0);
      else {
        assert.ok(fresh.every(r => r.device === f.win.connDevice && r.generation === String(f.listing.generation)));
        assert.deepEqual(fresh.flatMap(r => r.ids), f.listing.shots.map(s => s.id));
      }
      await f.verify();
    }
  });
}

test('a reordered partial batch reuses retained bytes and drops removed IDs', async () => {
  const {f, held, finish} = await pendingPreview(true);
  const [, b, , d, e] = f.listing.shots;
  f.listing.shots = [e, b, d];
  await f.ui.loadShots(true);
  const aborted = held.signal.aborted;
  await finish();
  assert.equal(aborted, false);
  assert.equal(f.requests.length, 2);
  assert.deepEqual([...f.ui.shots.thumbs.keys()].sort(), [b.id, d.id, e.id].sort());
  await f.verify();
});

test('retained previews appear on current cards before a newer read finishes', async () => {
  let first, next;
  const f = fixture(1, () => new Promise(resolve => {
    if (!first) first = resolve;
    else next = resolve;
  }));
  await f.ui.loadShots();
  const old = f.images[0];
  f.listing.shots.unshift({id: '1/42/20260101120001_0.png', time: 99});
  await f.ui.loadShots(true);
  first();
  await tick();
  assert.ok(!old.src && !f.images[0].src && f.images[1].src);
  next();
  await tick();
  assert.equal(f.requests.length, 2);
  await f.verify();
});

for (const batch of [false, true]) {
  for (const change of ['list', 'recovery', 'generation']) {
    test(`${batch ? 'batch' : 'single'}: cached previews during a slow read and ${change}`, async () => {
      let release, held, polls = 0;
      // The first single and the next 32 images finish. Hold the final one or two.
      const f = fixture(batch ? 35 : 34, req => {
        if (!held && f.requests.length === 3) {
          held = req;
          return new Promise(resolve => { release = resolve; });
        }
      }, false, (path, listing) => {
        if (++polls === 2 && change === 'recovery') throw Error('lost list');
        return structuredClone(listing);
      });
      await f.ui.loadShots();
      await tick();
      assert.equal(held.batch, batch);
      const old = f.images, original = old.map(img => img.src);
      const cached = new Map(f.listing.shots.slice(0, 33).map((s, i) => [s.id, original[i]]));
      assert.deepEqual(held.ids, f.listing.shots.slice(33).map(s => s.id));
      assert.ok([...cached.values()].every(url => f.live.has(url)));
      if (change === 'list') {
        if (batch) f.listing.shots.pop();
        else f.listing.shots.reverse();
      } else if (change === 'generation') {
        f.listing.generation++;
      } else {
        await f.ui.loadShots();
        assert.match(f.markup, /lost list/);
      }
      await f.ui.loadShots(change !== 'recovery');
      await tick();
      const current = f.images;
      try {
        assert.notEqual(current, old);
        assert.equal(f.requests.length, 3);
        assert.equal(held.signal.aborted, change === 'generation');
        const expected = f.listing.shots.map(s => change === 'generation' ? undefined : cached.get(s.id));
        assert.deepEqual(current.map(img => img.src), expected);
        assert.equal(f.live.size, change === 'generation' ? 0 : 33);
      } finally {
        release();
        await tick();
        await f.ui.shots.filling;
      }
      assert.deepEqual(old.map(img => img.src), original);
      assert.ok(old.every(img => !img.dataset.failed));
      assert.equal(f.images, current);
      if (change === 'generation') {
        const fresh = f.requests.slice(3);
        assert.ok(fresh.every(req => req.generation === '2'));
        assert.deepEqual(fresh.flatMap(req => req.ids), f.listing.shots.map(s => s.id));
      } else {
        assert.equal(f.requests.length, 3);
        for (const [i, s] of f.listing.shots.entries()) {
          if (cached.has(s.id)) assert.equal(current[i].src, cached.get(s.id));
        }
      }
      await f.verify();
    });
  }
}

// Hold the individual read after the first batch has returned its usable bytes.
async function heldFallback(holes) {
  let release, copies = 0;
  const gate = new Promise(resolve => { release = resolve; });
  const f = fixture(34, req => {
    if (f.requests.length === 2 && req.batch) return batchPacket(req.ids, req.device, missing);
    if (f.requests.length === 3 && !req.batch && req.ids[0] === missing[0]) return gate;
  }, false, (path, listing, body) => {
    if (path === '/api/shots/save') {
      assert.deepEqual(body.ids, [listing.shots[0].id]);
      listing.shots[0].saved = true;
      return {saved: ++copies};
    }
    return structuredClone(listing);
  });
  const ids = f.listing.shots.map(s => s.id), missing = holes.map(i => ids[i]);
  await f.ui.loadShots();
  await tick();
  const held = f.requests[2];
  assert.deepEqual(f.requests.map(r => r.ids), [[ids[0]], ids.slice(1, 33), [missing[0]]]);
  assert.equal(held.batch, false);
  assert.equal(f.live.size, 33 - holes.length);
  async function finish(response) {
    release(response);
    await tick();
    await f.ui.shots.filling;
  }
  return {f, held, ids, finish, get copies() { return copies; }};
}

for (const change of ['Save', 'quiet metadata']) {
  test(`ready siblings are visible before and after ${change} during a blocked fallback`, async () => {
    const run = await heldFallback([1]);
    const {f, ids, held, finish} = run;
    const old = f.images, before = old.map(img => img.src);
    let after;
    try {
      if (change === 'Save') {
        await f.ui.saveShots([f.ui.shots.list[0]]);
        await f.ui.shots.loading;
      } else {
        f.listing.shots[0].saved = true;
        await f.ui.loadShots(true);
      }
      await tick();
      assert.equal(run.copies, change === 'Save' ? 1 : 0);
      assert.match(f.markup, /On computer/);
      assert.notEqual(f.images, old);
      assert.equal(f.requests.length, 3);
      assert.equal(held.signal.aborted, false);
      after = f.images.map(img => img.src);
    } finally {
      await finish();
    }
    await f.load(true);
    assert.deepEqual(f.requests.slice(3).map(r => r.ids), [[ids[33]]]);
    assert.deepEqual(old.map(img => img.src), before);
    assert.ok(old.every(img => !img.dataset.failed));
    // Match both snapshots against the URLs checked for exact bytes and MIME.
    const expected = f.images.map((img, i) => i === 1 || i === 33 ? undefined : img.src);
    await f.verify();
    assert.deepEqual(after, expected);
    assert.deepEqual(before, expected);
  });
}

test('mixed gaps leave ready previews visible and retry only the failed fallback', async () => {
  const holes = [1, 4, 7];
  const {f, ids, finish} = await heldFallback(holes);
  const before = f.images.map(img => img.src);
  await finish(new Response('{}', {status: 502}));
  await f.load(true);
  assert.deepEqual(f.requests.slice(3).map(r => r.ids), [[ids[4]], [ids[7]], [ids[33]]]);
  assert.equal(f.images[1].alt, 'Preview failed');
  assert.equal(f.live.size, 33);
  await f.load();
  assert.deepEqual(f.requests.slice(6).map(r => r.ids), [[ids[1]]]);
  const expected = f.images.map((img, i) => holes.includes(i) || i === 33 ? undefined : img.src);
  await f.verify();
  assert.deepEqual(before, expected);
});

test('a late fallback cannot publish or start another obsolete read after invalidation', async () => {
  for (const change of ['remove', 'generation', 'device']) {
    const {f, held, ids, finish} = await heldFallback([1, 4]);
    const old = f.images, before = old.map(img => img.src);
    try {
      if (change === 'remove') f.listing.shots = [];
      if (change === 'generation') f.listing.generation++;
      if (change === 'device') {
        f.ui.resetShots();
        f.win.connDevice = f.listing.device = 'b';
      }
      await f.ui.loadShots(true);
      await tick();
      assert.ok(held.signal.aborted);
      assert.equal(f.requests.length, 3);
      assert.equal(f.live.size, 0);
      assert.ok(f.images.every(img => !img.src));
    } finally {
      await finish();
    }
    assert.deepEqual(old.map(img => img.src), before);
    assert.ok(old.every(img => !img.dataset.failed));
    const fresh = f.requests.slice(3);
    assert.deepEqual(fresh.flatMap(r => r.ids), change === 'remove' ? [] : ids);
    assert.ok(fresh.every(r => r.device === f.win.connDevice && r.generation === String(f.listing.generation)));
    await f.verify();
  }
});

test('a retained batch with one missing thumbnail falls back only for the missing ID', async () => {
  const {f, held, finish} = await pendingPreview(true, {dropDuplicates: false});
  const missing = held.ids[1];
  f.listing.shots.reverse();
  await f.ui.loadShots(true);
  await finish(batchPacket(held.ids, held.device, [missing]));
  assert.deepEqual(f.requests.slice(2).map(r => r.ids), [[missing]]);
  await f.verify();
});

test('removing and re-adding one ID in a retained batch requires fresh bytes for that ID', async () => {
  const {f, held, finish} = await pendingPreview(true, {dropDuplicates: false});
  const [removed] = f.listing.shots.splice(1, 1);
  await f.ui.loadShots(true);
  f.listing.shots.unshift(removed);
  await f.ui.loadShots(true);
  assert.equal(held.signal.aborted, false);
  await finish();
  assert.deepEqual(f.requests.slice(2).map(r => r.ids), [[removed.id]]);
  await f.verify();
});

test('a slow batch cannot retry or publish after removal, generation or device replacement', async () => {
  for (const change of ['remove', 'generation', 'device']) {
    let release;
    const f = fixture(8, ({batch}) => {
      if (batch && !release) return new Promise(resolve => { release = resolve; });
    });
    await f.ui.loadShots();
    await tick();
    const old = f.images;
    assert.ok(old[0].src);
    assert.equal(f.requests.length, 2);
    await f.ui.loadShots(true);
    await f.ui.loadShots();
    assert.equal(f.requests.length, 2);
    assert.equal(f.requests[1].signal.aborted, false);
    if (change === 'device') {
      f.ui.resetShots();
      f.win.connDevice = f.listing.device = 'b';
    } else if (change === 'generation') {
      f.listing.generation++;
      f.listing.shots[0].saved = true;
    } else f.listing.shots.splice(1); // remove every ID in the held batch
    const next = f.ui.loadShots();
    await Promise.resolve();
    release(change === 'remove' ? new Response('', {status: 502}) : undefined);
    await next;
    await tick();
    assert.ok(f.requests[1].signal.aborted);
    assert.ok(old.slice(1).every(img => !img.src && !img.dataset.failed));
    if (change === 'remove') assert.equal(f.requests.length, 2);
    assert.ok(f.requests.slice(2).every(r => r.device === f.win.connDevice && r.generation === String(f.listing.generation)));
    await f.verify();
  }
});

test('a rejected target stops all retries until the next list arrives', async () => {
  const f = fixture(40, ({batch, generation}) => {
    if (batch && generation === '1') return new Response('{}', {status: 409});
  });
  await f.load();
  assert.equal(f.requests.length, 2);
  assert.equal(f.live.size, 1);
  f.listing.generation = 2;
  await f.load(true);
  assert.ok(f.requests.slice(2).every(r => r.generation === '2'));
  await f.verify();
});

test('destroy during a slow single read discards it without fetching the next group', async () => {
  let finish;
  const f = fixture(40, () => new Promise(resolve => { finish = resolve; }));
  await f.ui.loadShots();
  const pending = f.ui.shots.filling;
  f.ui.destroy();
  assert.ok(f.requests[0].signal.aborted);
  finish();
  await pending;
  assert.equal(f.requests.length, 1);
  assert.equal(f.live.size, 0);
  assert.ok(f.images.every(img => !img.src && !img.dataset.failed));
});
