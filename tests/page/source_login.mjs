// The store's "Add a source" login handling and GitHub token field, run in node against
// the real module ui/store-ui.js. A login typed into the address must leave the
// address field (into the login fields) before anything is sent, and stay out of it.
import { createRequire } from "module";
import assert from "node:assert/strict";
const require = createRequire(import.meta.url);
const StoreUI = require("../../ui/store-ui.js");
const fail = msg => { console.log("FAIL " + msg); process.exit(1); };

const { moveLogin, sourceToken } = StoreUI;

function form(url, username = "", password = "") {
  const details = { open: false };
  const field = value => ({ value, closest: () => details });
  return { details, elements: { url: field(url), username: field(username), password: field(password) } };
}

let f = form("https://alice:s3cr%40t@repo.example/fdroid/repo");
moveLogin(f);
if (f.elements.url.value !== "https://repo.example/fdroid/repo") fail("address still holds the login: " + f.elements.url.value);
if (f.elements.username.value !== "alice" || f.elements.password.value !== "s3cr@t") fail("login not moved into its fields");
if (!f.details.open) fail("login fields not shown");

f = form("https://alice:fromurl@repo.example/repo", "typed", "typedpw");
moveLogin(f);
if (f.elements.url.value.includes("fromurl") || f.elements.username.value !== "typed" || f.elements.password.value !== "typedpw")
  fail("typed login replaced, or address kept the login");

// Undecodable logins and unusual spellings the URL parser accepts still lose their login; undecodable bytes stay as typed.
for (const [url, address, user, pass] of [
  ["https://alice:100%done@repo.example/private/repo", "https://repo.example/private/repo", "alice", "100%done"],
  ["https:\t//alice:s3cret@repo.example/repo", "https://repo.example/repo", "alice", "s3cret"],
  ["ht\ntps://alice:s3cret@repo.example/repo", "https://repo.example/repo", "alice", "s3cret"],
  ["https:alice:s3cret@repo.example/repo", "https://repo.example/repo", "alice", "s3cret"],
  ["\u0000https://alice:s3cret@repo.example/repo", "https://repo.example/repo", "alice", "s3cret"],
  ["https://alice:%FF@repo.example/private/repo", "https://repo.example/private/repo", "alice", "%FF"],
  ["https://al%20ice:p%40ss:word@repo.example/r", "https://repo.example/r", "al ice", "p@ss:word"],
  ["https://alice:p%FF\u00e4@repo.example/repo", "https://repo.example/repo", "alice", "p%FF\u00e4"],
  ["fdroidrepos://alice:pw@repo.example/repo?fingerprint=AB", "fdroidrepos://repo.example/repo?fingerprint=AB", "alice", "pw"],
  ["https://alice@repo.example/repo", "https://repo.example/repo", "alice", ""],
]) {
  f = form(url);
  moveLogin(f);
  if (f.elements.url.value !== address) fail(`address kept the login: ${url} -> ${f.elements.url.value}`);
  if (f.elements.username.value !== user || f.elements.password.value !== pass)
    fail(`login for ${url}: ${f.elements.username.value} / ${f.elements.password.value}`);
}

// An address the parser rejects that may hold a login is refused and left as typed, never sent.
for (const url of ["https://alice\\name:pw@repo.example/repo", "https:\\\\alice:s3cret@repo.example/repo", "fdroidrepos://alice:p\\w@repo.example/repo", "https://alice:s3cret@repo example/repo", "https:alice:s3cret@repo example/repo", "https://repo.example:bad\\a@b"]) {
  f = form(url);
  if (moveLogin(f) !== false) fail("accepted an invalid address with a login: " + url);
  if (f.elements.username.value || f.elements.password.value) fail("guessed a login from an invalid address: " + url);
}

for (const url of ["https://repo.example/repo", "not a url", "https://repo.example/a@b", "fdroidrepos:///a@b", "fdroidrepos:/a@b", "https://repo.example/r?x=a@b#c@d"]) {
  f = form(url);
  moveLogin(f);
  if (f.elements.url.value !== url || f.elements.username.value) fail("changed an address without a login: " + url);
}

const html = sourceToken({ id: "github", name: "GitHub releases", token: { set: true, from: "saved", rejected: true } });
if (!html.includes("rejected") || !html.includes('data-clear-token="github"')) fail("token row: " + html);
if (sourceToken({ id: "fdroid", name: "F-Droid" }) !== "") fail("token field on a source without one");

{
  const doc = { activeElement: null, querySelectorAll: () => [] };
  let forms = [], markup, close;
  const list = {
    set innerHTML(html) {
      markup = html;
      doc.activeElement = null;
      forms = Array.from(html.matchAll(/<form class="source-token" data-token="([^"]+)"/g), ([, id]) => ({
        dataset: { token: id },
        elements: { token: {
          value: "", focus() { doc.activeElement = this; },
          setSelectionRange(start, end) { this.selectionStart = start; this.selectionEnd = end; },
        } },
        reset() { this.elements.token.value = ""; },
        closest() { return this; },
      }));
    },
    querySelectorAll: selector => selector === "[data-token]" ? forms : [],
  };
  const dialog = { open: true, addEventListener(event, fn) { if (event === "close") close = fn; } };
  const repo = { value: "https://repo.example/", reset() { this.value = ""; } };
  const github = { id: "github", name: "GitHub releases", kind: "github", url: "https://github.com", token: { set: true, from: "saved" } };
  const other = { ...github, id: "other", name: "Other", url: "https://other.example" };
  let sources = [github, other], answer;
  const posts = [];
  const ui = StoreUI.mount({
    document: doc, $: id => ({ sourcesList: list, sourcesDialog: dialog, addSource: repo })[id],
    api: async (path, body) => {
      if (body) { posts.push(body); return { message: "Updated" }; }
      if (path.startsWith("/api/search?")) return { apps: [], sources: [] };
      return answer || { sources };
    },
  });
  const field = id => forms.find(form => form.dataset.token === id).elements.token;
  await ui.loadSources();
  let finish;
  answer = new Promise(resolve => { finish = resolve; });
  const reload = ui.loadSources();
  field("github").value = "placeholder-draft";
  field("github").focus();
  field("github").setSelectionRange(2, 6);
  sources = [other, { ...github, token: { ...github.token, rejected: true } }];
  finish({ sources });
  await reload;
  answer = null;
  assert.equal(field("github").value, "placeholder-draft");
  assert.equal(field("other").value, "");
  assert.equal(doc.activeElement, field("github"));
  assert.deepEqual([doc.activeElement.selectionStart, doc.activeElement.selectionEnd], [2, 6]);
  assert.match(markup, /rejected/);
  assert.doesNotMatch(markup, /placeholder-draft/);
  await ui.searchSources();
  assert.equal(field("github").value, "placeholder-draft");
  assert.equal(repo.value, "https://repo.example/");
  assert.deepEqual(posts, []);
  assert.doesNotMatch(JSON.stringify(ui.sourceState), /placeholder-draft/);
  for (const source of [{ ...github, account: "second" }, { ...github, account: "second", url: "https://changed.example" }]) {
    sources = [source];
    await ui.loadSources();
    assert.equal(field("github").value, "");
    field("github").value = "placeholder-draft";
  }
  sources = [];
  await ui.loadSources();
  sources = [github];
  await ui.loadSources();
  assert.equal(field("github").value, "");
  const edits = [];
  for (const action of ["clear", "save"]) {
    answer = new Promise(resolve => { finish = resolve; });
    field("github").value = `${action}-placeholder`;
    if (action === "clear") {
      list.onclick({ target: { closest: selector => selector === "[data-clear-token]" && { form: forms[0], dataset: { clearToken: "github" } } } });
    } else {
      list.onsubmit({ target: forms[0], preventDefault() {} });
    }
    assert.equal(field("github").value, "");
    await new Promise(resolve => setImmediate(resolve));
    field("github").value = `after-${action}`;
    field("github").focus();
    field("github").setSelectionRange(3, 3);
    sources = action === "clear" ? [{ ...github, token: { set: false, from: null } }] : [github];
    finish({ sources });
    await new Promise(resolve => setImmediate(resolve));
    answer = null;
    assert.equal(ui.sourceState.sources[0].token.set, action === "save");
    edits.push([field("github").value, doc.activeElement === field("github"), field("github").selectionStart]);
  }
  assert.deepEqual(posts, [
    { action: "clear-token", source: "github" },
    { action: "set-token", source: "github", token: "save-placeholder" },
  ]);
  assert.deepEqual(edits, [["after-clear", true, 3], ["after-save", true, 3]]);
  sources = [{ ...github, token: { set: true, from: "env" } }];
  await ui.loadSources();
  assert.equal(field("github").value, "");
  field("github").value = "another-placeholder";
  ui.clearOnSwitch();
  assert.equal(field("github").value, "");
  assert.equal(repo.value, "");
  field("github").value = "close-placeholder";
  dialog.open = false;
  close();
  assert.equal(field("github").value, "");
}

const slow = "https://a:" + "%FF".repeat(4000) + "@repo.example/r", t0 = Date.now();
f = form(slow); moveLogin(f);
if (Date.now() - t0 > 200 || f.elements.password.value !== "%FF".repeat(4000)) fail("decoding malformed escapes is slow or wrong");
console.log("ok");
