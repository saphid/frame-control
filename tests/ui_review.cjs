const test = require('node:test'), assert = require('node:assert/strict');
const fs = require('node:fs'), vm = require('node:vm');
const {workspaceFixture, html, ConnectionUI, StoreUI, InputPad} = require('./workspace_fixture.cjs');
const store = fs.readFileSync(require.resolve('../ui/store.html'),'utf8');
const pick = (s,a,b) => s.slice(s.indexOf(a),s.indexOf(b,s.indexOf(a)));
const tick = async () => { for (let i=0;i<16;i++) await Promise.resolve(); };

function connectionFixture(extraHooks = {}) {
  const f = workspaceFixture(), c = f.context;
  c.window.connDevice = 'a';
  c.devGen = 1;
  c.fetch = async () => ({ ok: true, json: async () => ({}) });
  f.run('const UI_KEY="test";' + pick(html, 'const HEADSET_FREE =', '// What a panel shows'));

  const disp = { list: [], port: null, seq: 0 };
  const storeUI = StoreUI.mount({
    document: c.document, window: c.window, location: c.location, $: f.el, esc: c.esc,
    api: (...a) => c.api(...a), shared: f.shared, bind: false,
  });
  const desk = { panels: [], focus: null, shown: null, pick: '', loaded: false, error: '' };
  const inputPad = InputPad.mount({
    document: c.document, window: c.window, $: f.el,
    api: (...a) => c.api(...a), shared: f.shared, bind: false,
    cancelAnimationFrame() {},
    hooks: { getDesk: () => desk },
  });
  const ui = ConnectionUI.mount({
    document: c.document, window: c.window, location: c.location, $: f.el, esc: c.esc,
    api: async path => path === '/api/devices' ? { devices: [], active: null, networks: [], kinds: {} } : { hostname: 'Frame', games: [], flatpaks: [], services: {}, os: {}, disk: {} },
    shared: f.shared, startPolling: false, bind: false,
    hooks: {
      getDisp: () => disp,
      padReset: () => (extraHooks.padReset ? extraHooks.padReset() : inputPad.padReset()),
      ctrlReset: () => (extraHooks.ctrlReset ? extraHooks.ctrlReset() : inputPad.ctrlReset()),
      clearStoreOnSwitch: () => storeUI.clearOnSwitch(),
      ...extraHooks,
    },
  });
  ui.link.s = { phase: 'connected' };
  ui.link.device = 'a';
  ui.link.phase = 'connected';
  ui.link.rev = 0;
  ui.link.live = true;
  Object.assign(c, { ui, storeUI, inputPad, desk, disp, sourceState: storeUI.sourceState, pad: inputPad.pad, ctrl: inputPad.ctrl, desktopBattery: ui.desktopBattery });
  return Object.assign(f, { ui, storeUI, inputPad, desk, disp });
}

test('helper starts and status reads name the headset shown when requested',async()=>{
  const f=connectionFixture(),c=f.context,requests=[];
  c.fetch=async(path,opts)=>{requests.push({path,opts});return {ok:true,json:async()=>({state:'ready'})};};
  await f.run("api('/api/input?start=1')");
  await f.run("api('/api/touch?start=1')");
  c.window.connDevice='b';
  await f.run("api('/api/input')");
  assert.deepEqual(requests.map(r=>r.opts.headers['X-Frame-Device']),['a','a','b']);
  assert.ok(requests.every(r=>r.opts.method===undefined&&r.opts.body===undefined));
  delete c.window.connDevice; // A local iOS server has one fixed SSH route.
  await f.run("api('/api/touch?start=1')");
  assert.equal(requests[3].opts.headers['X-Frame-Device'],undefined);
  f.ui.destroy();
});

test('a late input failure cannot replay A keystrokes on B',async()=>{
  const f=connectionFixture(),c=f.context,writes=[];let rejectA;
  f.inputPad.pad.state='ready';
  f.inputPad.pad.keys.add(29);
  c.fetch=(path,opts)=>{writes.push({device:opts.headers['X-Frame-Device'],events:JSON.parse(opts.body).events});return writes.length===1?new Promise((_,reject)=>rejectA=reject):Promise.resolve({ok:true,json:async()=>({state:'ready',sent:true})});};
  f.inputPad.padSend({key:'for A'});
  f.ui.onConnection({phase:'connected',device:{id:'b',name:'B'},devices_rev:1,now:0});
  assert.equal(f.inputPad.pad.state,'off');assert.equal(f.inputPad.pad.queue.length,0);
  assert.equal(f.inputPad.pad.keys.size,0,'old modifier state must not follow the headset switch');
  rejectA(Error('lost A'));await tick();f.inputPad.pad.state='ready';f.inputPad.padSend({key:'for B'});await tick();
  assert.equal(writes.length,2);assert.equal(writes[1].device,'b');assert.equal(writes[1].events[0].key,'for B');
  f.ui.destroy();
});

test('switching headsets closes the Android preview and disarms its install button', async () => {
  const f = connectionFixture(), c = f.context, requests = [];
  const dlg = f.el('androidImportDlg'), go = f.el('androidImportGo');
  dlg.close = () => { dlg.open = false; f.listeners['androidImportDlg-close'](); };
  c.AbortController = AbortController;
  c.window.frameApp = { pathForFile: file => '/tmp/' + file.name };
  c.fetch = async (_, opts) => {
    const { action } = JSON.parse(opts.body), device = opts.headers['X-Frame-Device'];
    requests.push([action, device]);
    return { ok: true, json: async () => ({ token: 'preview', plan: {
      label: 'Game A', apk: 'game-a.apk', obb: [], runtime: { name: 'Lepton A', api: 30 },
    } }) };
  };
  f.run(pick(html, 'async function importAndroidFiles(', '// ---- sideloaded titles'));
  const pending = c.importAndroidFiles([{ name: 'game-a.apk' }], 'a');
  await tick();
  assert.match(f.el('androidImportWarnings').textContent, /Lepton A ready .*API 30/);
  assert.equal(go.disabled, false);
  f.ui.onConnection({ phase: 'connected', device: { id: 'a', name: 'A' }, devices_rev: 0, now: 0 });
  assert.equal(dlg.open, true);
  f.ui.onConnection({ phase: 'connected', device: { id: 'b', name: 'B' }, devices_rev: 1, now: 0 });
  assert.equal(dlg.open, false);
  assert.equal(go.disabled, true);
  assert.equal(go.onclick, null);
  for (const id of ['androidImportWarnings', 'androidImportName', 'androidImportFiles']) {
    assert.equal(f.el(id).textContent, '');
  }
  go.click();
  await pending;
  assert.deepEqual(requests, [['inspect', 'a'], ['discard', 'a']]);
  f.ui.destroy();
});

test('a device switch discards completed install results and the open detail',()=>{
  const f=connectionFixture();
  f.storeUI.sourceState.jobs.set('test:one',{done:true,result:{package:'app.on.a',game_data:true}});
  f.storeUI.sourceState.detail={app:{}};
  f.el('appDetail').open=true;
  f.el('storageResult').textContent='Old headset storage';
  f.el('desktopBatteryAlert').checked=true;
  f.ui.desktopBattery.pending={condition:'low',at:0};f.ui.desktopBattery.latched=true;f.ui.desktopBattery.lastAlert=42;
  f.ui.onConnection({phase:'connected',device:{id:'b',name:'B'},devices_rev:1,now:0});
  assert.match(f.el('storageResult').textContent,/Headset changed/);
  assert.equal(f.el('desktopBatteryAlert').checked,false);
  assert.equal(f.ui.desktopBattery.pending,null);
  assert.equal(f.ui.desktopBattery.latched,false);
  assert.equal(f.ui.desktopBattery.lastAlert,42);
  assert.match(f.el('desktopBatteryStatus').textContent,/Off.*Headset changed/);
  assert.equal(f.storeUI.sourceState.jobs.size,0);assert.equal(f.storeUI.sourceState.detail,null);assert.equal(f.el('appDetail').open,false);
  f.ui.destroy();
});

for (const lateFailure of [false,true]) test(`headset switch removes old panel actions before refresh (late failure: ${lateFailure})`,async()=>{
  const f=connectionFixture(),c=f.context,requests=[];
  Object.assign(c,{toast(){},setOnline(){},act:async(_l,fn)=>fn(),fetch:(path,opts)=>new Promise((resolve,reject)=>requests.push({path,opts,resolve,reject}))});
  f.run(pick(html,'function failed(el, e) {','async function act('));
  f.run(pick(html,'let panelSeq = 0;','// ---- Read-only power observation'));
  const response = panels => ({ok:true,json:async()=>({panels})});
  const initial=f.el('panelsRefresh').onclick();
  requests[0].resolve(response([{key:'valve.steam.desktopgame.12',title:'A private notes'}]));await initial;
  assert.match(f.el('panelList').innerHTML,/A private notes/);
  // Refreshing the same headset does not discard its existing list.
  f.ui.onConnection({phase:'connected',device:{id:'a',name:'A'},devices_rev:0,now:0});
  assert.match(f.el('panelList').innerHTML,/data-panel=/);
  const old=f.el('panelsRefresh').onclick();
  f.ui.onConnection({phase:'connected',device:{id:'b',name:'B <Frame>'},devices_rev:1,now:0});
  assert.doesNotMatch(f.el('panelList').innerHTML,/data-panel=|A private notes/,'old Show actions must disappear immediately, before B answers');
  assert.match(f.el('panelList').innerHTML,/Waiting for B &lt;Frame&gt;/);
  assert.equal(requests.length,2,'switch reset must not issue a focus command');
  if(lateFailure)requests[1].reject(Error('old headset transport failed'));
  else requests[1].resolve(response([{key:'valve.steam.desktopgame.13',title:'A late panel'}]));
  await old;
  assert.doesNotMatch(f.el('panelList').innerHTML,/data-panel=|A late panel|transport failed/,'old read cannot restore the previous headset list');
  const current=f.el('panelsRefresh').onclick();
  requests[2].resolve(response([{key:'valve.steam.desktopgame.12',title:'B game'}]));await current;
  assert.match(f.el('panelList').innerHTML,/B game/);
  assert.doesNotMatch(f.el('panelList').innerHTML,/A private notes/);
  f.el('panelList').onclick({target:{closest:()=>({dataset:{panel:'valve.steam.desktopgame.12'}})}});
  assert.equal(requests[3].opts.headers['X-Frame-Device'],'b');
  assert.deepEqual(JSON.parse(requests[3].opts.body),{action:'focus',key:'valve.steam.desktopgame.12'});
  requests[3].resolve({ok:true,json:async()=>({message:'Asked SteamVR to show the panel.'})});await tick();
  f.ui.destroy();
});

test('only a preview matching current diagnostics consent can be sent or copied',async()=>{
  const els=new Map(),$=id=>{if(!els.has(id))els.set(id,{checked:false,value:'',textContent:'',children:[]});return els.get(id);};let pending=[],sent;
  const c={$ ,api:(path,body)=>path==='/api/report/preview'?new Promise(resolve=>pending.push({body,resolve})):Promise.resolve({}),log(){},renderContact(){}};vm.createContext(c);
  vm.runInContext(pick(html,'const bug = {','function openBugReport()'),c);
  vm.runInContext(pick(html,'$("bugForm").onsubmit =','if (window.frameApp && window.frameApp.onReportProblem)'),c);
  $('bugForm').reportValidity=()=>true;$('bugDiag').checked=true;$('bugLogs').checked=true;
  const a=vm.runInContext('loadBugPreview()',c);$('bugLogs').checked=false;const b=vm.runInContext('loadBugPreview()',c);
  assert.doesNotMatch(vm.runInContext('bugReportText().body',c),/SECRET/);
  pending[1].resolve({text:'safe summary'});await b;pending[0].resolve({text:'SECRET SERVER LOG'});await a;
  c.api=(path,body)=>{if(path==='/api/report')sent=body;return Promise.resolve({id:'stub',message:'stub'});};
  await $('bugForm').onsubmit({preventDefault(){}});assert.equal(sent.diagnostics,'safe summary');
  $('bugDiag').checked=false;await vm.runInContext('loadBugPreview()',c);
  assert.doesNotMatch(vm.runInContext('bugReportText().body',c),/safe summary|SECRET/);
  $('bugDiag').checked=true;c.api=(path,body)=>new Promise(resolve=>pending.push({body,resolve}));
  const late=vm.runInContext('loadBugPreview()',c);$('bugDiag').checked=false;await vm.runInContext('loadBugPreview()',c);
  pending[2].resolve({text:'LATE SECRET'});await late;
  assert.doesNotMatch(vm.runInContext('bugReportText().body',c),/SECRET/);
});

test('Discord links in settings and the report dialog all take the one invite URL',()=>{
  const links=[...html.matchAll(/<a [^>]*data-discord[^>]*>/g)].map(m=>m[0]);
  assert.equal(links.length,2);
  for(const a of links){assert.match(a,/target="_blank"/);assert.match(a,/rel="noopener noreferrer"/);assert.doesNotMatch(a,/href=/);}
  assert.equal((html.match(/discord\.gg\//g)||[]).length,1);
  const anchors=[{},{}],c={document:{querySelectorAll:sel=>{assert.equal(sel,'a[data-discord]');return anchors;}}};vm.createContext(c);
  vm.runInContext(pick(html,'const DISCORD_URL =','$("bugDiag").onchange'),c);
  assert.deepEqual(anchors.map(a=>a.href),['https://discord.gg/eq8VMhqGYw','https://discord.gg/eq8VMhqGYw']);
});

function reportFixture(t) {
  const f = connectionFixture({parkReport: () => f.context.parkReport()});
  t.after(() => f.ui.destroy());
  const {context, el} = f, form = el('repForm');
  const fields = ['repPkg', 'repVer', 'repLabel', 'repSrc', 'repNotes', 'repRating', 'repRuntime', 'repFile'];
  form.elements = Object.fromEntries(fields.map(id => [id, el(id)]));
  form.reset = () => { for (const id of fields) el(id).value = id === 'repRuntime' ? 'instance' : ''; };
  el('repPkg').checkValidity = () => !!el('repPkg').value;
  context.document.querySelector = selector => {
    const name = selector.match(/name="(repRating|repRuntime)"/)?.[1];
    return name && (!selector.includes(':checked') || el(name).value) ? el(name) : null;
  };
  const requests = [];
  context.fetch = async (path, opts) => {
    requests.push(JSON.parse(opts.body));
    return {ok:true, json:async () => ({message:'Saved'})};
  };
  context.toast = context.log = () => {};
  f.run(pick(html, '// ---- compatibility reports:', '\nloadReports();'));
  context.loadReports = () => {};
  const switchTo = id => f.ui.onConnection({phase:'connected', device:{id, name:id}, devices_rev:1, now:0});
  return {el, context, requests, switchTo, open:context.openReport, save:() => form.onsubmit({preventDefault(){}})};
}

const reportApp = {package:'org.example.app', version:'1', label:'App', source:'Store'};

test('APK report returns only on the original headset, package and version', t => {
  const {el, open, switchTo, requests} = reportFixture(t);
  open(reportApp);
  const edits = {repNotes:'  first line\nsecond line  ', repLabel:'My app', repSrc:'My build', repRating:'issues', repRuntime:'other'};
  for (const [id, value] of Object.entries(edits)) el(id).value = value;
  switchTo('b');
  assert.equal(el('repDlg').open, false);
  open(reportApp);
  assert.equal(el('repNotes').value, '');
  el('repNotes').value = 'Second headset';
  switchTo('a');
  for (const target of [{...reportApp, package:'org.example.other'}, {...reportApp, version:'2'}]) {
    open(target);
    assert.equal(el('repNotes').value, '');
    assert.equal(el('repRating').value, '');
    el('repCancel').click();
  }
  open(reportApp);
  for (const [id, value] of Object.entries(edits)) assert.equal(el(id).value, value, id);
  el('repCancel').click();
  switchTo('b');
  open(reportApp);
  assert.equal(el('repNotes').value, 'Second headset');
  switchTo('a');
  open(reportApp);
  assert.equal(el('repNotes').value, '');
  assert.deepEqual(requests, []);
});

test('APK report kept after a failed save is forgotten after an explicit successful save', async t => {
  const {el, context, open, switchTo, requests, save} = reportFixture(t);
  open(reportApp);
  el('repNotes').value = 'Keep until saved';
  el('repRating').value = 'works';
  const fetch = context.fetch;
  context.fetch = async () => ({ok:false, status:400, json:async () => ({error:'Not saved'})});
  await save();
  assert.equal(el('repMsg').textContent, 'Not saved');
  switchTo('b'); switchTo('a'); open(reportApp);
  assert.equal(el('repNotes').value, 'Keep until saved');
  context.fetch = fetch;
  await save();
  assert.equal(el('repDlg').open, false);
  switchTo('b'); switchTo('a'); open(reportApp);
  assert.equal(el('repNotes').value, '');
  assert.equal(requests.length, 1);
  assert.equal(requests[0].notes, 'Keep until saved');
});

test('APK report entered by hand resumes by choice, not in a blank report or after Escape', t => {
  const {el, open, switchTo, requests} = reportFixture(t);
  el('repNew').click();
  el('repPkg').value = reportApp.package;
  el('repVer').value = 'manual';
  el('repNotes').value = 'Typed by hand';
  switchTo('b');
  el('repNew').click();
  assert.equal(el('repDraft').hidden, true);
  assert.equal(el('repNotes').value, '');
  switchTo('a');
  open(reportApp);
  assert.equal(el('repNotes').value, '');
  el('repCancel').click();
  el('repNew').click();
  assert.equal(el('repNotes').value, '');
  const resume = el('repDraft');
  assert.equal(resume.hidden, false);
  assert.match(resume.innerHTML, /org\.example\.app · manual/);
  resume.value = '0'; resume.onchange();
  assert.equal(el('repVer').value, 'manual');
  assert.equal(el('repNotes').value, 'Typed by hand');
  el('repDlg').close();
  switchTo('b'); switchTo('a'); el('repNew').click();
  assert.equal(resume.hidden, true);
  assert.deepEqual(requests, []);
});

test('APK report chooser preserves separate drafts before either has a package or version', t => {
  const {el, switchTo, requests} = reportFixture(t);
  const resume = el('repDraft');
  for (const label of ['First app', 'Other app']) {
    el('repNew').click();
    el('repLabel').value = label;
    el('repNotes').value = `Notes for ${label}`;
    switchTo('b');
    el('repNew').click();
    assert.equal(resume.hidden, true);
    switchTo('a');
  }
  el('repNew').click();
  assert.match(resume.innerHTML, /First app · No version/);
  assert.match(resume.innerHTML, /Other app · No version/);
  resume.value = '1'; resume.onchange();
  assert.equal(el('repNotes').value, 'Notes for Other app');
  el('repCancel').click();
  el('repNew').click();
  resume.value = '0'; resume.onchange();
  assert.equal(el('repNotes').value, 'Notes for First app');
  assert.deepEqual(requests, []);
});

for (const parked of [false, true]) {
  for (const outcome of ['saved', 'edited', 'rejected']) {
    test(`APK report late reply after ${parked ? 're-parking' : 'resume'}: ${outcome}`, async t => {
      const {el, context, open, switchTo, save} = reportFixture(t);
      let reply;
      context.fetch = () => new Promise(resolve => { reply = resolve; });
      open(reportApp);
      el('repNotes').value = 'Submitted';
      el('repRating').value = 'works';
      const saving = save();
      switchTo('b'); switchTo('a'); open(reportApp);
      assert.equal(el('repNotes').value, 'Submitted');
      const pendingSaveDisabled = el('repSave').disabled;
      if (outcome === 'edited') el('repNotes').value = 'Later edit';
      if (parked) switchTo('b');
      const ok = outcome !== 'rejected';
      reply({ok, status:ok ? 200 : 409, json:async () => ({})});
      await saving;
      if (!parked) {
        assert.equal(el('repDlg').open, outcome !== 'saved');
        assert.equal(el('repSave').disabled, false);
        switchTo('b');
      }
      switchTo('a'); open(reportApp);
      assert.equal(el('repNotes').value, {saved:'', edited:'Later edit', rejected:'Submitted'}[outcome]);
      assert.equal(pendingSaveDisabled, true);
    });
  }
}

test('APK report late success retires only the submitted copy of identical manual reports', async t => {
  const {el, context, switchTo, save} = reportFixture(t);
  let reply;
  context.fetch = () => new Promise(resolve => { reply = resolve; });
  function enterReport() {
    el('repNew').click();
    el('repPkg').value = reportApp.package;
    el('repVer').value = reportApp.version;
    el('repRating').value = 'issues';
    el('repNotes').value = 'Same text';
  }
  enterReport();
  const saving = save();
  switchTo('b'); switchTo('a'); enterReport();
  switchTo('b'); switchTo('a'); el('repNew').click();
  const resume = el('repDraft');
  assert.equal(resume.innerHTML.match(/org\.example\.app/g).length, 2);
  reply({ok:true, status:200, json:async () => ({})});
  await saving;
  assert.equal(resume.innerHTML.match(/org\.example\.app/g).length, 1);
  resume.value = '0'; resume.onchange();
  assert.equal(el('repNotes').value, 'Same text');
});

for (const status of [200, 409]) test(`APK report late save (${status}) affects only the interrupted draft`, async t => {
  const {el, context, open, switchTo, save} = reportFixture(t);
  let reply;
  context.fetch = () => new Promise(resolve => { reply = resolve; });
  open(reportApp);
  el('repNotes').value = 'First headset';
  el('repRating').value = 'works';
  const saving = save();
  switchTo('b'); open(reportApp);
  el('repNotes').value = 'Second headset';
  assert.equal(el('repSave').disabled, false);
  reply({ok:status === 200, status, json:async () => ({})});
  await saving;
  assert.equal(el('repDlg').open, true);
  assert.equal(el('repNotes').value, 'Second headset');
  assert.equal(el('repMsg').textContent, '');
  switchTo('a'); open(reportApp);
  assert.equal(el('repNotes').value, status === 200 ? '' : 'First headset');
});

test('APK report ignores file details from an earlier editor after switching', async t => {
  const {el, context, open, switchTo} = reportFixture(t);
  let reply;
  context.upload = () => new Promise(resolve => { reply = resolve; });
  open(reportApp);
  el('repFile').files = [{name:'old.apk'}];
  const reading = el('repFile').onchange();
  switchTo('b'); open(reportApp);
  reply({apk:{package:'org.example.old', version:'2', label:'Old'}});
  await reading;
  assert.equal(el('repPkg').value, reportApp.package);
  assert.equal(el('repFileNote').textContent, '');
});

test('clearing Steam search invalidates a pending query and loads browse instead',async()=>{
  const f=workspaceFixture();
  const pending=[];
  const storeUI = StoreUI.mount({
    document: f.context.document, window: f.context.window, location: f.context.location, $: f.el, esc: f.context.esc,
    api: path => new Promise(resolve => pending.push({ path, resolve })),
    shared: f.shared, bind: false,
  });
  storeUI.gm.country = 'US'; storeUI.gm.src = 'store';
  f.el('gmQ').value = 'Portal';
  const a = storeUI.searchStore();
  f.el('gmQ').value = '';
  const b = storeUI.searchStore();
  assert.match(pending[1].path,/\/browse\?cc=US/);
  pending[1].resolve({results:[{name:'VR starting point'}]});await b;
  pending[0].resolve({results:[{name:'Portal'}]});await a;
  assert.equal(storeUI.gm.storeQ,null);assert.equal(storeUI.gm.store[0].name,'VR starting point');assert.equal(storeUI.gm.loading,false);
  storeUI.destroy();
});

test('failed installed reads remain unknown or stale with retry, never successful empty',async()=>{
  const els=new Map(),$=id=>{if(!els.has(id))els.set(id,{textContent:'',innerHTML:'',setAttribute(){}});return els.get(id);};
  const st={installed:new Map(),needsData:new Set(),jobs:new Map(),view:'installed',q:'',loading:false,apps:[],page:0,installedState:'unknown',installedError:'',installedRequest:0};
  const c={$ ,st,api:async()=>{throw Error('offline');},toast(){},document:{querySelectorAll:()=>[]},PER_PAGE:8,catLabel:x=>x,esc:x=>x};vm.createContext(c);
  vm.runInContext(pick(store,'async function loadInstalled() {','async function search('),c);vm.runInContext(pick(store,'function list() {','function card('),c);vm.runInContext(pick(store,'function render(error) {','function turn('),c);
  await vm.runInContext('loadInstalled()',c);vm.runInContext('render()',c);
  assert.doesNotMatch($('content').innerHTML,/Nothing installed yet/);assert.match($('content').innerHTML,/data-retry-installed/);
  st.installed.set('app',{package:'app',label:'Cached App'});st.installedState='ready';
  c.card=()=>'<button>Cached App</button>';await vm.runInContext('loadInstalled()',c);vm.runInContext('render()',c);
  assert.match($('content').innerHTML,/Cached App/);assert.match($('content').innerHTML,/data-retry-installed/);
  c.api=async()=>({apps:[]});await vm.runInContext('loadInstalled()',c);vm.runInContext('render()',c);
  assert.match($('content').innerHTML,/Nothing installed yet/);assert.doesNotMatch($('content').innerHTML,/data-retry-installed/);
});

test('capture control discards old releases, timers and readiness on a target switch',async()=>{
  const f=connectionFixture(),c=f.context,writes=[];let rejectA;
  Object.assign(f.inputPad.ctrl,{on:true,state:'ready'});
  f.inputPad.ctrl.held.add('left');
  f.inputPad.ctrl.keys.add(30);
  f.desk.panels=[{window:4}];f.desk.focus='old';f.desk.shown='old';f.desk.loaded=true;
  c.fetch=(path,opts)=>{writes.push({device:opts.headers['X-Frame-Device'],events:JSON.parse(opts.body).events});return writes.length===1?new Promise((_,reject)=>rejectA=reject):Promise.resolve({ok:true,json:async()=>({state:'ready',sent:true})});};
  f.inputPad.ctrlSend([{key:30,down:false}]);
  f.ui.onConnection({phase:'connected',device:{id:'b',name:'B'},devices_rev:1,now:0});
  assert.equal(f.inputPad.ctrl.on,false);assert.equal(f.inputPad.ctrl.state,'off');assert.equal(f.inputPad.ctrl.held.size,0);assert.equal(f.desk.panels.length,0);
  rejectA(Error('lost A'));await tick();
  assert.equal(f.inputPad.ctrl.queue.length,0);assert.equal(f.inputPad.ctrl.retryAt,0);assert.equal(writes.length,1);
  f.ui.destroy();
});

test('late installation completion cannot populate the new headset detail',async()=>{
  const f=workspaceFixture(),offer={source:'catalog',id:'one',name:'One',package:'app.one',downloadable:true};
  let finish,progress,refreshes=0;
  const storeUI = StoreUI.mount({
    document: f.context.document, window: f.context.window, location: f.context.location, $: f.el, esc: f.context.esc,
    api: async () => ({ job: 'a' }),
    runJob: async (_label, _key, start, update) => { progress = update; await start(); return new Promise(resolve => finish = resolve); },
    shared: f.shared, bind: false,
  });
  storeUI.sourceState.detail = { app: { name: 'One', offers: [offer] }, choice: 0 };
  const origLoadAndroid = storeUI.loadAndroid;
  // Verify refresh isn't called after switch by tracking /api/android requests
  let androidCalls = 0;
  const storeUI2 = StoreUI.mount({
    document: f.context.document, window: f.context.window, location: f.context.location, $: f.el, esc: f.context.esc,
    api: async path => { if (path === '/api/android') androidCalls++; return { job: 'a', apps: [] }; },
    runJob: async (_label, _key, start, update) => { progress = update; await start(); return new Promise(resolve => finish = resolve); },
    shared: f.shared, bind: false,
  });
  storeUI2.sourceState.detail = { app: { name: 'One', offers: [offer] }, choice: 0 };
  const pending = storeUI2.installStoreApp(); await tick();
  f.shared.devGen++; storeUI2.sourceState.jobs.clear(); f.el('detailInstall').textContent = 'New headset';
  progress({ stage: 'Installing', percent: 90 }); finish({ package: 'app.one', game_data: true }); await pending;
  assert.equal(storeUI2.sourceState.jobs.size, 0);
  assert.equal(f.el('detailInstall').textContent, 'New headset');
  assert.equal(androidCalls, 0);
  assert.equal(refreshes, 0);
  storeUI.destroy(); storeUI2.destroy();
});

test('late input startup and touch poll responses cannot re-enable the old target',async()=>{
  const f=workspaceFixture();let finish;
  const inputPad = InputPad.mount({
    document: f.context.document, window: f.context.window, $: f.el,
    clientPreferences: { ready: Promise.resolve(), get: () => null, set() {} },
    api: () => new Promise(resolve => finish = resolve),
    shared: f.shared, bind: false,
  });
  const start = inputPad.padStart(); f.shared.devGen++; inputPad.pad.state = 'off'; finish({ state: 'ready' }); await start;
  assert.equal(inputPad.pad.state, 'off');
  inputPad.ctrl.on = true; inputPad.ctrl.state = 'off';
  const poll = inputPad.ctrlPoll(0); f.shared.devGen++; inputPad.ctrl.on = false; finish({ state: 'ready' }); await poll;
  assert.equal(inputPad.ctrl.state, 'off');
  inputPad.destroy();
});
