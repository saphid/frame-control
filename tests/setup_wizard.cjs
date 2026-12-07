const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const wizard = require("../ui/setup-wizard.js");

function makeDom() {
  const elements = new Map();
  const listeners = {};
  function makeClassList() {
    const set = new Set();
    return {
      add(k) { set.add(k); },
      remove(k) { set.delete(k); },
      toggle(k, on) { if (on === undefined) on = !set.has(k); on ? set.add(k) : set.delete(k); return on; },
      contains(k) { return set.has(k); },
    };
  }
  function makeEl(id, tag = "div") {
    const el = {
      id,
      tagName: tag.toUpperCase(),
      hidden: false,
      disabled: false,
      open: false,
      value: "",
      textContent: "",
      className: "",
      dataset: {},
      classList: makeClassList(),
      _innerHTML: "",
      set innerHTML(html) {
        this._innerHTML = html;
        for (const m of html.matchAll(/\bid="([^"]+)"/g)) {
          if (!elements.has(m[1])) {
            const child = makeEl(m[1]);
            if (m[1] === "setupAlias") child.value = "frame";
            if (m[1] === "setupPort") child.value = "22";
            elements.set(m[1], child);
          }
        }
      },
      get innerHTML() { return this._innerHTML; },
      setAttribute(k, v) { this[k] = v; },
      showModal() { this.open = true; },
      close() {
        this.open = false;
        if (listeners[id + "-close"]) listeners[id + "-close"]();
      },
      focus() {},
      addEventListener(k, fn) { listeners[id + "-" + k] = fn; },
      appendChild(node) { if (node && node.id) elements.set(node.id, node); return node; },
    };
    if (id) elements.set(id, el);
    return el;
  }
  const head = makeEl("__head", "head");
  const body = makeEl("__body", "body");
  const document = {
    head,
    body,
    getElementById(id) { return elements.get(id) || null; },
    createElement(tag) { return makeEl("", tag); },
  };
  return { document, elements, listeners };
}

function makeStorage() {
  const map = new Map();
  return {
    getItem(k) { return map.has(k) ? map.get(k) : null; },
    setItem(k, v) { map.set(k, String(v)); },
    removeItem(k) { map.delete(k); },
  };
}

test("validation helpers accept valid inputs and reject unsafe values", () => {
  assert.equal(wizard.validateAlias("frame").ok, true);
  assert.equal(wizard.validateAlias("").alias, "frame");
  assert.equal(wizard.validateAlias("-bad").ok, false);
  assert.equal(wizard.validateAlias("bad alias").ok, false);

  assert.equal(wizard.validatePort("").port, 22);
  assert.equal(wizard.validatePort("2222").port, 2222);
  assert.equal(wizard.validatePort("0").ok, false);
  assert.equal(wizard.validatePort("70000").ok, false);
  assert.equal(wizard.validatePort("abc").ok, false);

  assert.equal(wizard.validateHost("192.168.1.40").ok, true);
  assert.equal(wizard.validateHost("192.168.1.40:2222").ok, true);
  assert.equal(wizard.validateHost("[fe80::1]:2222").ok, true);
  assert.equal(wizard.validateHost("").ok, false);
  assert.equal(wizard.validateHost("192.168.1.1:99999").ok, false);
  assert.equal(wizard.validateHost("-oProxyCommand=x").ok, false);
});

test("candidateRows escapes untrusted text and highlights selected candidate", () => {
  const html = wizard.candidateRows([
    { host: "192.168.1.42", ip: "192.168.1.42", port: 22, devkit_reachable: true, advertised: true, login: "<script>", rtt_ms: 5 },
  ], "192.168.1.42");
  assert.match(html, /Devkit ready/);
  assert.match(html, /Selected/);
  assert.doesNotMatch(html, /<script>/);
  assert.match(html, /&lt;script&gt;/);
});

test("2-step wizard discovers headset, polls waiting_for_pairing_mode, and completes pairing", async () => {
  const { document } = makeDom();
  const calls = [];
  let pairCount = 0;
  let pairedResult = null;
  const api = async (endpoint, body) => {
    calls.push([endpoint, body]);
    if (endpoint === "/api/setup/discover") {
      return {
        candidates: [{ host: "192.168.1.42", ip: "192.168.1.42", port: 22, devkit_reachable: true, ssh_reachable: true, rtt_ms: 4 }],
      };
    }
    if (endpoint === "/api/setup/pair-devkit") {
      pairCount += 1;
      if (pairCount === 1) {
        return { ok: false, status: "waiting_for_pairing_mode", retry_after_ms: 10, message: "Open Pair new host" };
      }
      return { ok: true, status: "paired", alias: body.alias, host: body.host, message: "Paired!" };
    }
    throw new Error("unexpected endpoint " + endpoint);
  };

  const ctrl = wizard.mount({
    document,
    api,
    onPaired: res => { pairedResult = res; },
    sleep: async () => {},
    storage: makeStorage(),
  });

  await ctrl.open({ reason: "menu", autoDiscover: false });
  assert.equal(document.getElementById("setupWizardDlg").open, true);

  await ctrl.discover();
  assert.equal(document.getElementById("setupHost").value, "192.168.1.42");
  assert.equal(document.getElementById("setupStep1Badge").textContent, "✓");

  const res = await ctrl.pair();
  assert.equal(res.ok, true);
  assert.equal(pairCount, 2);
  assert.equal(pairedResult.alias, "frame");
  assert.equal(document.getElementById("setupStep2Badge").textContent, "✓");
  assert.equal(document.getElementById("setupDoneBtn").textContent, "Done");
});

test("unreachable devkit recommends terminal fallback and fallback button invokes callback", async () => {
  const { document } = makeDom();
  let fallbackArgs = null;
  const api = async (endpoint) => {
    if (endpoint === "/api/setup/pair-devkit") {
      return { ok: false, status: "unreachable", error: "Devkit not reachable", fallback_recommended: true };
    }
    return { candidates: [] };
  };

  const ctrl = wizard.mount({
    document,
    api,
    onTerminalFallback: args => { fallbackArgs = args; return true; },
    sleep: async () => {},
    storage: makeStorage(),
  });

  await ctrl.open({ alias: "frame-2", host: "10.0.0.9", port: 2222, autoDiscover: false });
  const res = await ctrl.pair();
  assert.equal(res.ok, false);
  assert.equal(ctrl.state.fallbackRecommended, true);
  assert.equal(document.getElementById("setupTerminalBtn").classList.contains("highlight"), true);

  await document.getElementById("setupTerminalBtn").onclick();
  assert.deepEqual(fallbackArgs, { alias: "frame-2", host: "10.0.0.9:2222", port: 2222 });
});

test("checkFirstRun opens once when needs_setup is true and remembers dismissal", async () => {
  const { document } = makeDom();
  const storage = makeStorage();
  const api = async (endpoint) => {
    if (endpoint === "/api/setup/status") return { local: false, needs_setup: true, active_alias: "frame" };
    return { candidates: [] };
  };
  const ctrl = wizard.mount({ document, api, storage, sleep: async () => {} });
  await ctrl.checkFirstRun();
  assert.equal(document.getElementById("setupWizardDlg").open, true);
  ctrl.close();
  assert.equal(storage.getItem(wizard.DISMISSED_KEY), "1");

  // Second instance in same session respects dismissal
  const dom2 = makeDom();
  const ctrl2 = wizard.mount({ document: dom2.document, api, storage, sleep: async () => {} });
  await ctrl2.checkFirstRun();
  assert.equal(dom2.document.getElementById("setupWizardDlg").open, false);
});

test("inline scripts in ui/index.html parse cleanly with no syntax errors", () => {
  const html = fs.readFileSync(path.join(__dirname, "..", "ui", "index.html"), "utf8");
  assert.match(html, /<script src="\/setup-wizard\.js"><\/script>/);
  const scripts = [...html.matchAll(/<script(?:\s[^>]*)?>([\s\S]*?)<\/script>/g)];
  assert.ok(scripts.length > 0);
  for (let i = 0; i < scripts.length; i++) {
    const code = scripts[i][1].trim();
    if (!code) continue;
    new vm.Script(code, { filename: `ui/index.html#script-${i}` });
  }
});
