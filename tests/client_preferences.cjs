const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(require.resolve('../ui/index.html'), 'utf8');

async function session(native, initial = {}, duringRead) {
  const saved = { ...initial }, element = { checked: true, disabled: false };
  const storage = { getItem: key => saved[key] ?? null, setItem: (key, value) => { saved[key] = String(value); } };
  for (const key of ['mvSeparate', 'padUsed']) Object.defineProperty(storage, key, {
    get: () => saved[key], set: value => { saved[key] = String(value); },
  });
  const calls = [];
  const context = vm.createContext({ window: { frameApp: native ? { preferences: native } : undefined }, localStorage: storage,
    $: () => element, log: (...args) => calls.push(args),
    api: async () => ({ state: 'off' }), padStart: () => calls.push('start'), padShow: s => calls.push(s.state) });
  const marker = html.indexOf('// ---- client preferences');
  const start = marker >= 0 ? marker : html.indexOf('$("mvSeparate").checked =');
  vm.runInContext(html.slice(start, html.indexOf('$("macview").onclick', start)), context);
  if (duringRead) duringRead(context, element);
  await vm.runInContext('typeof clientPreferences === "undefined" ? Promise.resolve() : clientPreferences.ready', context);
  return { element, saved, calls, context, async change(value) {
    element.checked = value; element.onchange({ target: element });
    await new Promise(resolve => setImmediate(resolve));
  } };
}

test('a layout choice survives moving from one native local origin to another', async () => {
  const values = {};
  const native = { read: async () => ({ ...values }), write: async (key, value) => { values[key] = value; } };
  const first = await session(native);
  await first.change(false);
  assert.equal(first.element.checked, false);
  const second = await session(native); // fresh origin storage
  assert.equal(second.element.checked, false);
});

test('native values win over stale origin values and missing values migrate', async () => {
  const values = { mvSeparate: '0' };
  const native = { read: async () => ({ ...values }), write: async (key, value) => { values[key] = value; } };
  const page = await session(native, { mvSeparate: '1', padUsed: '1' });
  assert.equal(page.element.checked, false);
  assert.equal(values.padUsed, '1');
});

test('ordinary browser storage and a failed native read retain usable choices', async () => {
  assert.equal((await session(null, { mvSeparate: '0' })).element.checked, false);
  const native = { read: async () => { throw Error('Unavailable'); }, write: async () => true };
  const page = await session(native, { mvSeparate: '0' });
  assert.equal(page.element.checked, false);
  assert.equal(page.element.disabled, false);
});

test('starting input during a native read wins over its stale remembered value', async () => {
  let resolveRead;
  const writes = [];
  const native = { read: () => new Promise(resolve => { resolveRead = resolve; }), write: async (key,value) => writes.push({key,value}) };
  const page = await session(native, {}, context => {
    vm.runInContext("clientPreferences.set('padUsed','1')",context);
    resolveRead({padUsed:'0'});
  });
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(vm.runInContext("clientPreferences.get('padUsed')",page.context),'1');
  assert.deepEqual(writes,[{key:'padUsed',value:'1'}]);
});

test('one failed migration does not hide another native preference', async () => {
  const native = {read:async()=>({padUsed:'1'}),write:async()=>{throw Error('disk unavailable');}};
  const page=await session(native,{mvSeparate:'0'});
  assert.equal(page.element.checked,false);
  assert.equal(vm.runInContext("clientPreferences.get('padUsed')",page.context),'1');
});

test('privacy choices that cannot be read: the page says so, and neither shows the notice nor saves anything', () => {
  const start = html.indexOf('const telemetry = {'), end = html.indexOf('async function loadTelemetry', start);
  assert.ok(start > 0 && end > start);
  const seen = (problem, blocked = null, undeleted = false) => {
    const elements = {}, calls = [];
    const context = vm.createContext({ telemetryReady: false, flushPendingTabs() {}, setRepHint() {}, $: id => elements[id] ??= {},
      api: async (...args) => { calls.push(args); } });
    vm.runInContext(html.slice(start, end), context);
    context.renderTelemetry({ problem, undeleted, usage: !problem, compat: false, diagnostics: false, noticeShown: false, blocked, queued: 0, id: 'abcdefghij', sent: [] });
    return { hidden: elements.privacyNotice.hidden, status: elements.tStatus.textContent, calls: calls.length, none: elements.tNone.hidden,
      again: elements.tAgain.hidden, off: ["tUsage", "tCompat", "tDiag"].map(id => elements[id].disabled).join() };
  };
  assert.deepEqual({ ...seen("it's damaged") }, { hidden: true, calls: 0, none: false, again: true, off: "false,false,false",
    status: "The file with your choices is damaged, so nothing is sent until you choose again. Tick what you want to share, or keep everything off." });
  assert.deepEqual({ ...seen('Permission denied') }, { hidden: true, calls: 0, none: true, again: false, off: "true,true,true",  // no claim that would be wrong once it can be read
    status: "Frame Control couldn't read the file with your choices (Permission denied). As soon as it can, the choices you saved count again. Check again to see them." });
  assert.equal(seen(null, null, true).status, "What's turned off isn't sent. Events that were already waiting for it may not be deleted yet.");
  assert.equal(seen("it's damaged", 'turned off here').status, "Nothing is being sent: turned off here. The file with your choices is damaged, so nothing is sent until you choose again. Tick what you want to share, or keep everything off.");
  assert.equal(seen(null, 'turned off here').status, 'Nothing is being sent: turned off here.');
  assert.deepEqual(["it's damaged", 'Permission denied', null].map(problem => seen(problem).none), [false, true, true]);
  const first = seen(null);
  assert.deepEqual([first.hidden, first.calls], [false, 1]);
});

test('sharing more says thanks only if it was saved', async () => {
  const start = html.indexOf('const telemetry = {'), end = html.indexOf('const telemetryLoaded');
  assert.ok(start > 0 && end > start);
  for (const fails of [false, true]) {
    let problem;
    const elements = {}, toasts = [], sent = [];
    const context = vm.createContext({ document: {}, $: id => elements[id] ??= {}, toast: text => toasts.push(text), location: {},
      api: async (path, body) => { sent.push(body); if (fails && body) throw new Error('disk full'); return { problem }; } });
    vm.runInContext(html.slice(start, end), context);
    context.renderTelemetry = () => {};
    await elements.noticeMore.onclick();
    assert.equal(toasts.length, 1);
    assert.match(toasts[0], fails ? /^Couldn't save: disk full/ : /^Thanks!/);
    problem = 'Permission denied';  // still
    elements.tAgain.hidden = false;
    await elements.tAgain.onclick();
    assert.equal(sent.at(-1), undefined);  // it only looks
    assert.equal(toasts.at(-1), "Your choices still can't be read.");
    problem = null;
    await elements.tAgain.onclick();
    assert.equal(toasts.length, 2);
    await elements.tNone.onclick();
    assert.deepEqual({ ...sent.filter(Boolean).at(-1) }, { usage: false, compat: false, diagnostics: false });
  }
});

test('one privacy choice at a time, and an older answer never replaces a newer one', async () => {
  const start = html.indexOf('const telemetry = {'), end = html.indexOf('const telemetryLoaded');
  const boxes = ['tUsage', 'tCompat', 'tDiag'], all = [...boxes, 'tNone', 'noticeMore'];
  const page = () => {
    const body = { focus() {} }, document = { activeElement: body, body }, asked = [], elements = {}, toasts = [];
    const $ = id => elements[id] ??= { focus() { document.activeElement = this; } };
    const context = vm.createContext({ document, $, toast: text => toasts.push(text), location: {}, telemetryReady: false, flushPendingTabs() {}, setRepHint() {},
      api: (path, change) => new Promise((resolve, reject) => asked.push({ change, reject,
        answer: s => resolve({ usage: false, compat: false, diagnostics: false, noticeShown: true, queued: 0, id: 'abcdefghij', sent: [], ...s }) })) });
    vm.runInContext(html.slice(start, end), context);
    return { $, asked, document, toasts, off: () => all.filter(id => $(id).disabled).join(), settled: () => new Promise(resolve => setImmediate(resolve)) };
  };
  // A choice, and then "Keep everything off" before the first one is saved.
  for (const fails of [false, true]) {
    const { $, asked, document, off, settled } = page();
    $('tDiag').focus();
    $('tDiag').onchange({ target: { checked: true } });
    assert.equal(off(), all.join());
    document.activeElement = document.body;  // as browsers do when it's disabled
    $('tNone').onclick();
    $('noticeMore').onclick();
    assert.deepEqual(asked.map(({ change }) => ({ ...change })), [{ diagnostics: true }]);
    if (fails) asked[0].reject(new Error('disk full')); else asked[0].answer({ diagnostics: true });
    await settled();
    assert.equal(off(), '');
    assert.equal(document.activeElement, $('tDiag'));
    if (fails) {  // the box goes back to what's saved, also if nobody answers any more
      assert.ok(!$('tDiag').checked);
      assert.equal(asked[1].change, undefined);
      asked[1].answer({});
      await settled();
    }
    assert.equal($('tDiag').checked, !fails);
    $('tNone').onclick();
    assert.deepEqual({ ...asked.at(-1).change }, { usage: false, compat: false, diagnostics: false });
  }
  // Asked before the choice, or while it was being saved, and answered afterwards. Also two questions.
  for (const when of ['before', 'while']) {
    const { $, asked, settled } = page();
    if (when === 'before') $('tAgain').onclick();
    $('tDiag').onchange({ target: { checked: true } });
    if (when === 'while') $('tAgain').onclick();  // or "Show what's been sent"
    const [question, choice] = when === 'before' ? asked : [...asked].reverse();
    choice.answer({ diagnostics: true });
    await settled();
    question.answer({});
    await settled();
    assert.equal($('tDiag').checked, true, when);
  }
  // "Check again" once: it says so if there's still no answer, and not if the panel says something else now.
  for (const [then, says] of [[null, 1], [{ problem: 'Permission denied' }, 1], [{ problem: "it's damaged" }, 0], [{}, 0]]) {
    const { $, asked, toasts, settled } = page();
    $('tAgain').onclick();
    asked[0].answer({ problem: 'Permission denied' });
    await settled();
    toasts.length = 0;
    $('tAgain').onclick();
    if (then) asked[1].answer(then); else asked[1].reject(new Error('gone'));
    await settled();
    assert.equal(toasts.length, says, JSON.stringify(then));
  }
  // "Check again" twice: whichever answer comes last, or if the second one never comes.
  for (const order of [[0, 1], [1, 0], [0]]) {
    const { $, asked, toasts, settled } = page();
    $('tAgain').onclick();
    $('tAgain').onclick();
    for (const n of order) {
      asked[n].answer(order[0] === 1 && n === 0 ? { problem: 'Permission denied' } : { usage: true });
      await settled();
    }
    if (order.length === 1) asked[1].reject(new Error('gone'));
    await settled();
    assert.deepEqual([$('tUsage').checked, $('tUsage').disabled, toasts], [true, false, []]);
  }
});
