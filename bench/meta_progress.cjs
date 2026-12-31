// node bench/meta_progress.cjs BASE_DIR CANDIDATE_DIR [pairs] [--controls]
const { chromium } = require("playwright-core");
const fs = require("node:fs");
const path = require("node:path");

function source(root) {
  const read = name => fs.readFileSync(path.join(root, "ui", name), "utf8");
  const html = read("index.html");
  function block(from, to) {
    const i = html.indexOf(from), j = html.indexOf(to, i);
    if (i < 0 || j < i || i !== html.lastIndexOf(from)) throw Error("source markers");
    return html.slice(i, j);
  }
  const apps = block('<div class="page on" data-page="apps">', '<div class="page" data-page="tools">');
  const jobs = block("const installing = new Set(), queued = new Set();", "async function runTransferJob(");
  if (/<script/i.test(apps)) throw Error("unexpected Apps script");
  return {
    page: '<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" ' +
      'content="default-src \'none\'; style-src \'unsafe-inline\'; script-src \'unsafe-inline\'">' +
      '<style>' + read("app.css") + '</style><body><main>' + apps + '</main><span id="jobs"><span id="jobsText"></span></span>',
    store: read("store-ui.js"),
    run: sample.toString().replace("// JOB_LOOP", () => jobs)
  };
}

async function sample({ n, mode, audit }) {
  const $ = id => document.getElementById(id);
  const check = (ok, message) => { if (!ok) throw Error("fixture check: "+message); };
  const rows = Array.from({length:n}, (_, i) => ({id:String(100000+i), package:"org.example.game"+i,
    title:"Example "+i+" & Co", size:31457280+i, version:"1.0", version_code:10, min_sdk:28,
    skipped_files:i%13===6 ? ["example.obb"] : [], incompatible:i%17===5 ? "Unsupported" : ""}));
  const installed = rows.filter((a,i) => i%5===3).map(a => ({package:a.package, label:a.title}));
  const list = $("metaApps"), bar = $("metaProgress"), view = $("appStore"), calls = [];
  const pending = mode === "queued" ? 4 : 0, total = pending + 21 + (mode === "retry" ? 1 : 0);
  const job = "fixture", key = "meta:"+rows[0].id;
  const log = () => {}, toast = () => {}, renderHome = () => {}, loadQueue = () => ui.loadQueue();
  let resume, delay, gets = 0, running = 0;
  function setTimeout(fn, ms) {
    check(ms === 1500 && !resume, "unexpected timer");
    resume = fn;
  }
  async function api(url, body) {
    calls.push(url);
    if (url === "/api/meta" && !body) return {connected:true};
    if (url === "/api/meta?library=1") return {connected:true, apps:rows};
    if (url === "/api/meta" && body.action === "install" && body.app === rows[0].id && !body.test && !body.allowDowngrade)
      return {job, queued:pending ? 1 : 0, message:"Started"};
    if (url === "/api/queue") return {jobs:[{job, queued:!!pending, label:"Example install"}]};
    if (url === "/api/job?id=fixture") {
      gets++;
      if (gets <= pending) return {queued:true, done:false, stage:"Queued"};
      if (gets === 10 && mode === "retry") throw Error("synthetic interruption");
      if (gets === 10 && mode === "delay") {
        delay = new Promise(resolve => window.setTimeout(resolve, 150));
        await delay;
      }
      if (gets === total) return {queued:false, done:true, message:"Installed", result:{message:"Installed"}};
      return {queued:false, done:false, stage:"Copy", percent:++running*4};
    }
    if (url === "/api/android") return {apps:installed.concat({package:rows[0].package, label:rows[0].title}), imported:[]};
    throw Error("unexpected API");
  }
  // JOB_LOOP
  const ui = FrameStoreUI.mount({document, localStorage:null, api, runJob, installing, queued,
    setTimeout:()=>1, clearTimeout:()=>{}});
  $("appsInstalled").hidden = true;
  view.hidden = false;
  ui.androidApps = installed;
  const layout = () => { void document.body.offsetHeight; };
  const flush = async () => { for (let i=0; i<16; i++) await Promise.resolve(); };
  const changes = [], full = [];
  if (audit) {
    new MutationObserver(records => {
      for (const r of records) changes.push([gets, r.addedNodes.length, r.removedNodes.length]);
    }).observe(list, {childList:true});
    const desc = Object.getOwnPropertyDescriptor(Element.prototype, "innerHTML");
    Object.defineProperty(list, "innerHTML", {get:desc.get, set(value) {
      desc.set.call(this, value);
      full.push([gets, this.children.length, installing.has(key), queued.has(key), calls.at(-1) === "/api/android"]);
    }});
  }

  const start = performance.now();
  await ui.loadMeta(); layout();
  const first = performance.now() - start;
  check(list.children.length === n && list.getClientRects().length, "initial list");
  const button = () => list.querySelector('[data-meta-install="100000"]');
  const clicked = performance.now();
  button().click(); await flush(); layout();
  const click = performance.now() - clicked;
  check(installing.has(key) && resume, "start");
  if (mode === "away") view.hidden = true;
  layout();
  check(!!list.getClientRects().length === (mode !== "away"), "visibility");
  const polls = [];
  for (let i=1; i<=total; i++) {
    const poll = resume;
    resume = null;
    const before = performance.now();
    poll(); await flush();
    if (delay) { await delay; delay = null; await flush(); }
    layout();
    polls.push(performance.now() - before);
    check(gets === i && list.children.length === n, "poll");
    const actions = list.firstElementChild.querySelectorAll("[data-meta-install]");
    check(actions.length === 2 && [...actions].every(b => b.disabled === (i !== total)), "actions");
    check(list.firstElementChild.textContent.includes("Queued") === (i <= pending), "queue");
    if (i > pending && i < total) {
      check(!bar.hidden && bar.dataset.owner === key && bar.value === running*4, "progress");
      check($("metaState").textContent === rows[0].title+": Copy", "stage");
    } else check(bar.hidden, "unexpected progress");
    if (audit) for (let j=0; j<n; j++) {
      const row = list.children[j];
      check(row.querySelector(".t").textContent === rows[j].title, "order");
      check(!!row.querySelector("[data-meta-install]") === !rows[j].incompatible, "compatibility");
      check(row.textContent.includes("On the Frame") === (j%5===3 || (j===0 && i===total)), "installed");
    }
  }
  const back = performance.now();
  view.hidden = false; layout();
  const restore = performance.now() - back;
  const expected = ["/api/meta", "/api/meta?library=1", "/api/meta", "/api/queue",
    ...Array(total).fill("/api/job?id=fixture"), "/api/android"];
  check(JSON.stringify(calls) === JSON.stringify(expected) && running === 20, "request sequence");
  check(!resume && !installing.size && !queued.size && list.getClientRects().length &&
    button().textContent === "Install again" && list.firstElementChild.textContent.includes("Installed"), "completion");
  ui.destroy();
  const shape = {gets, bytes:new TextEncoder().encode(JSON.stringify([rows,installed])).length,
    elements:list.querySelectorAll("*").length};
  if (!audit) return {...shape, first, click, polls, restore};
  check(full[0][0] === 0 && full.at(-1)[4] && full.every(a => a[1] === n), "full refresh");
  check(changes[0][0] === 0 && changes[0][1] === n && changes[0][2] === 0, "initial insertion");
  const added = from => changes.slice(1).filter(([step]) => step >= from).reduce((sum, r) => sum+r[1], 0);
  return {...shape, full, changes, postClickRows:added(0), terminalRows:added(total), html:list.innerHTML};
}

async function run(src, params) {
  const browser = await chromium.launch({channel:"chrome", headless:true, chromiumSandbox:true,
    args:["--window-size=1200,800"]});
  try {
    const page = await browser.newPage({offline:true, serviceWorkers:"block", viewport:null});
    const errors = [];
    page.on("pageerror", e => errors.push(e));
    await page.setContent(src.page);
    await page.addScriptTag({content:src.store});
    const cdp = await page.context().newCDPSession(page);
    if (params.mode === "cpu4") await cdp.send("Emulation.setCPUThrottlingRate", {rate:4});
    await cdp.send("Performance.enable", {timeDomain:"threadTicks"});
    const cpu = async () => (await cdp.send("Performance.getMetrics")).metrics.find(x => x.name === "TaskDuration").value;
    const start = await cpu();
    const result = await page.evaluate("("+src.run+")("+JSON.stringify(params)+")");
    if (!params.audit) result.taskMs = 1000*((await cpu()) - start);
    if (errors.length) throw Error("page exception");
    return {...result, chrome:browser.version()};
  } finally {
    await browser.close();
  }
}

const sum = a => a.reduce((x,y) => x+y, 0);
function span(values) {
  const a = values.slice().sort((x,y) => x-y);
  return [(a[Math.floor((a.length-1)/2)]+a[Math.floor(a.length/2)])/2, a[0], a.at(-1)];
}
function phases({first, click, polls, restore, taskMs}, mode) {
  const q = mode === "queued" ? 4 : 0;
  const steady = polls.slice(q+1, -1);
  if (mode === "retry") steady.splice(8, 1); // GET 10 missed, then recovered.
  const pollWork = sum(polls), work = click + pollWork + restore;
  return {first, click, queued:sum(polls.slice(0,q)), firstRunning:polls[q], steady19:sum(steady),
    steadyMedian:span(steady)[0], worstSteady:Math.max(...steady), terminal:polls.at(-1), restore,
    pollWork, work, includingLoad:first+work, taskMs};
}

async function main() {
  const args = process.argv.slice(2);
  const controls = args.at(-1) === "--controls";
  if (controls) args.pop();
  const [base, candidate, count="5"] = args;
  const pairs = Number(count);
  if (args.length < 2 || args.length > 3 || !Number.isSafeInteger(pairs) || pairs < 0)
    throw Error("usage: node bench/meta_progress.cjs BASE_DIR CANDIDATE_DIR [pairs] [--controls]");
  const sources = {base:source(base), candidate:source(candidate)};
  const cases = controls ? ["cpu4","delay","retry"].map(mode => ({mode, n:200}))
    : ["visible","away","queued"].flatMap(mode => [25,200,1000].map(n => ({mode,n})));
  const data = cases.map(() => []);
  for (let rep=0; rep<=pairs; rep++) {
    const audit = rep === 0, round = audit ? 1 : rep;
    for (let k=0; k<cases.length; k++) {
      const j = (k+round-1)%cases.length, {mode,n} = cases[j];
      const order = (round+j)%2 ? ["base","candidate"] : ["candidate","base"];
      const pair = {};
      for (const side of order) pair[side] = await run(sources[side], {mode,n,audit});
      for (const key of ["chrome","gets","bytes","elements","html"])
        if (pair.base[key] !== pair.candidate[key]) throw Error("mismatched "+key);
      delete pair.base.html;
      delete pair.candidate.html;
      console.log(JSON.stringify({type:audit ? "audit" : "sample", mode, n, rep, order, ...pair}));
      if (!audit) data[j].push([phases(pair.base,mode), phases(pair.candidate,mode)]);
    }
  }
  if (pairs) data.forEach((rows, j) => {
    const ms = {};
    for (const key of Object.keys(rows[0][0])) {
      const base = span(rows.map(([a]) => a[key])), candidate = span(rows.map(([,b]) => b[key]));
      ms[key] = {base, candidate, saving:span(rows.map(([a,b]) => a[key]-b[key])),
        ratio:Math.min(base[0],candidate[0]) >= 1 ? base[0]/candidate[0] : null};
    }
    console.log(JSON.stringify({type:"summary", ...cases[j], pairs, ms}));
  });
}

// Keep local source paths, browser diagnostics and environment out of the results.
main().catch(e => {
  const reason = e.message.match(/fixture check: [a-z ]+|^mismatched \w+|^usage: [^\n]+/);
  console.error("Meta progress benchmark failed:", reason?.[0] || "check sources, dependencies and Chrome setup");
  process.exitCode = 1;
});
