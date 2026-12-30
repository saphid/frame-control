"""The connection pill, the offline banner and the Devices tab's selection: the page's own
functions from ui/connection-ui.js and styles from ui/app.css, run in Node against a minimal DOM (#87)."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import json
import pathlib
import re
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = (ROOT / "ui/index.html").read_text(encoding="utf-8")
CSS = (ROOT / "ui/app.css").read_text(encoding="utf-8")
CONN_UI_SRC = (ROOT / "ui/connection-ui.js").read_text(encoding="utf-8")
CONN_UI_PATH = str(ROOT / "ui/connection-ui.js")


def between(text, start, end):
    return text[text.index(start):text.index(end)]


SETUP = f"""
const assert = require('node:assert/strict');
const ConnectionUI = require({json.dumps(CONN_UI_PATH)});
const elements = new Map();
const $ = id => {{
  if (!elements.has(id)) elements.set(id, {{id, textContent: '', innerHTML: '', title: '', hidden: true, value: '', dataset: {{}}, contains: () => false, querySelectorAll: () => [], querySelector: () => ({{}})}});
  return elements.get(id);
}};
let refuse = false;
let statusReads = 0;
const shared = {{ online: false, state: null, devGen: 0 }};
const ui = ConnectionUI.mount({{
  document: {{ hidden: false, querySelectorAll: () => [], querySelector: () => null }},
  window: {{}},
  $,
  act: async (_label, fn) => refuse ? undefined : fn(),
  api: async path => {{
    if (path === '/api/status') return {{ hostname: 'fixture-' + ++statusReads }};
    if (path === '/api/devices') return {{ devices: [], networks: [] }};
    return {{ ok: true }};
  }},
  shared,
  bind: false,
  startPolling: false,
}});
ui.link.live = true;
// Freeze serverNow() at 1000 by setting link.offset = Date.now()/1000 - 1000.
ui.link.offset = Date.now() / 1000 - 1000;
const STAGES = [{{id: 'find', label: 'Finding the headset', state: 'done'}},
                {{id: 'identity', label: "Checking the headset's identity", state: 'failed'}}];
const changed = {{phase: 'failed', retry_at: 1012, device: {{id: 'd1', name: 'Office Frame'}}, network: {{name: 'Home'}},
  stages: STAGES, probes: [{{host: 'frame.local', detail: 'SSH identity changed'}}],
  error: {{stage: 'identity', short: 'SSH identity changed', hostkey: {{state: 'changed'}},
          message: 'This address answered with a different SSH identity from the one saved for Office Frame. '
                 + 'If not, a different device may be answering here.'}}}};
"""


@unittest.skipUnless(shutil.which("node"), "Node runs the page's own functions")
class LinkUI(unittest.TestCase):
    def run_page(self, checks):
        script = SETUP + "\n(async () => {\n" + checks + "\n  ui.destroy();\n})().catch(e => { console.error(e); process.exitCode = 1; });"
        r = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_the_pill_keeps_the_failure_detail_in_its_tooltip(self):
        # The connection redesign keeps the state and retry countdown in the pill,
        # with the full failure explanation in its tooltip and details dialog.
        self.run_page(r'''
  ui.link.s = changed;
  ui.renderPill();
  assert.match($('conn').innerHTML, /<b>Office Frame<\/b><span>Offline<span class="via"> · retrying in 12 s<\/span>/);
  assert.ok($('conn').title.includes(changed.error.message));
  assert.ok(!$('conn').title.includes('..'), $('conn').title);
  // Without a short reason: the stage that failed.
  ui.link.s = {...changed, retry_at: null, error: {stage: 'identity', message: 'Something.'}};
  ui.renderPill();
  assert.match($('conn').innerHTML, /<span>Offline<\/span>/);
  assert.ok($('conn').title.includes('Something.'));
''')

    def test_restart_reuses_attempt_but_refreshes_the_connected_page(self):
        self.run_page(r'''
  const connected = { phase: 'connected', device: {id: 'd1', name: 'Office Frame'},
    route_generation: 0, attempt: 1, status_id: 'before', now: 1000 };
  ui.onConnection(connected);
  await new Promise(setImmediate);
  assert.equal(statusReads, 1);
  ui.setOnline(false, 'Server unavailable');
  ui.onConnection({...connected});
  assert.match($('conn').innerHTML, /Connected/);
  assert.equal($('offline').hidden, false);
  assert.equal(statusReads, 1);

  // The server restarted and reconnected between updates. Only the status ID changed.
  ui.onConnection({...connected, status_id: 'after'});
  assert.equal($('offline').hidden, true);
  await new Promise(setImmediate);
  assert.equal(shared.online, true);
  assert.equal(shared.state.hostname, 'fixture-2');
  ui.onConnection({...connected, status_id: 'after'});
  assert.equal(statusReads, 2);
  assert.equal(shared.devGen, 0);
''')

    def test_reconnect_retires_pending_status_reads_and_their_offline_errors(self):
        # Use the page's API helper too. It can mark the whole page offline before refresh sees an error.
        self.run_page(between(PAGE, 'let devGen = 0;', 'async function act(') + r'''
  const window = {}, UI_KEY = 'fixture';
  const reads = [], prompts = [], timers = [];
  const response = (data, status = 200) => ({ok: status === 200, status, json: async () => data});
  const fetch = async path => path === '/api/status'
    ? new Promise(resolve => reads.push(resolve)) : response({devices: [], networks: []});
  const page = ConnectionUI.mount({window, $, api, bind: false, startPolling: false,
    setTimeout: (fn, delay) => timers.push(delay), clearTimeout() {},
    checkContactPrompt: () => prompts.push(page.shared.state?.hostname)});
  const setOnline = page.setOnline;
  const tick = () => new Promise(setImmediate);
  const connected = {phase: 'connected', device: {id: 'd1', name: 'Office Frame'},
    route_generation: 0, attempt: 1, status_id: 'A', now: 1000};
  page.onConnection(connected);
  reads[0](response({hostname: 'A'})); await tick();
  page.setOnline(false, 'Server unavailable');
  page.refresh();  // A regular poll is waiting as the server restarts.
  page.onConnection({...connected, status_id: 'B'});
  assert.equal(reads.length, 3, 'B needs its own status read');
  page.onConnection({...connected, phase: 'connecting', attempt: 2, status_id: null});
  const latest = {...connected, attempt: 2, status_id: 'C'};
  page.onConnection(latest);
  page.onConnection({...latest});
  assert.equal(reads.length, 4, 'exactly one read for C');
  reads[3](response({hostname: 'C'})); await tick();
  const scheduled = timers.length;
  reads[1](response({hostname: 'late A'})); await tick();
  reads[2](response({offline: true, error: 'Connection reset'}, 503)); await tick();
  page.onConnection({...latest});
  assert.equal(reads.length, 4);
  assert.equal(page.shared.state.hostname, 'C');
  assert.equal(page.shared.stateRead.valid, true);
  assert.equal(page.shared.online, true);
  assert.equal($('offline').hidden, true);
  assert.deepEqual(prompts, ['A', 'C']);
  assert.equal(timers.length, scheduled);
  page.refresh();
  reads[4](response({offline: true, error: 'Connection lost'}, 503)); await tick();
  assert.equal($('offline').hidden, false, 'a current offline error still counts');
  page.destroy();
''')

    def test_older_server_without_status_ids_still_refreshes_on_phase_change(self):
        self.run_page(r'''
  const connected = { phase: 'connected', device: {id: 'd1', name: 'Office Frame'}, now: 1000 };
  ui.onConnection(connected);
  await new Promise(setImmediate);
  ui.onConnection({...connected, now: 1001});
  assert.equal(statusReads, 1);
  ui.onConnection({...connected, phase: 'connecting'});
  ui.onConnection(connected);
  assert.equal(statusReads, 2);
''')

    def test_the_banner_never_doubles_a_full_stop(self):
        # "…may be answering here.." and "…(Developer Mode must be on).." (#87).
        self.run_page(r'''
  ui.link.s = changed;
  ui.renderBanner();
  assert.equal($('offDetail').textContent, 'Office Frame on Home. Tried frame.local: SSH identity changed. Trying again in 12 s.');
  ui.link.s = {...changed, probes: [
    {host: 'frame.local', detail: "The Frame didn't accept this computer's SSH key. Set Up Connection pairs this computer with it again (Developer Mode must be on)."},
    {host: '100.64.0.2', detail: 'No answer'}]};
  ui.renderBanner();
  const text = $('offDetail').textContent;
  assert.ok(!/\.\./.test(text), text);
  assert.ok(text.includes("frame.local: the Frame didn't accept"), text);
  assert.ok(text.includes('must be on); 100.64.0.2: no answer. Trying'), text);
  assert.equal(ConnectionUI.asClause('SSH identity changed.'), 'SSH identity changed');  // abbreviations keep their case
  assert.equal(ConnectionUI.asClause('Answered in 3 ms'), 'answered in 3 ms');
''')

    def test_the_devices_list_keeps_the_whole_message_within_reach(self):
        self.run_page(r'''
  ui.link.s = changed;
  const [dot, text, full] = ui.deviceStatus({active: true, addresses: []});
  assert.equal(dot, 'off');
  assert.equal(text, 'SSH identity changed');
  assert.equal(full, changed.error.message);  // the row's tooltip
''')

    def test_saved_alias_is_selectable_while_the_previous_connection_is_active(self):
        self.run_page(r'''
  const old = {id:'alias-sample', alias:'sample', name:'sample', transient:true, active:true, addresses:[]};
  const saved = {id:'saved', alias:'sample', name:'Renamed', active:false, addresses:[]};
  const page = ConnectionUI.mount({window:{}, $, bind:false, startPolling:false,
    api:async () => ({active:old.id, devices:[old,saved], networks:[], kinds:{}})});
  page.link.live = true;
  page.link.s = {phase:'connected',device:old};
  await page.loadDevices();
  assert.equal(page.dv.sel,old.id);
  assert.match($('devSel').innerHTML,/value="alias-sample" selected/);
  assert.match($('devList').innerHTML,/data-use="saved">Use this headset/);
  assert.match($('devDetail').innerHTML,/previous connection/);
  assert.match($('devDetail').innerHTML,/Renamed/);
  assert.doesNotMatch($('devDetail').innerHTML,/hasn't configured/);
  page.destroy();
''')

    def test_using_a_headset_selects_it(self):
        # After "Use this headset" on Office Frame, the last headset's details stayed on show.
        self.run_page(r'''
  ui.dv.data = { devices: [], networks: [], kinds: {} };
  ui.dv.list = [
    {id: 'd0', name: 'Living Room Frame', active: true, addresses: []},
    {id: 'd1', name: 'Office Frame', active: false, addresses: []},
  ];
  ui.dv.sel = 'd0';
  ui.dv.found = 'x';
  ui.dv.editing = 'y';
  await ui.useDevice('d1');
  assert.equal(ui.dv.sel, 'd1');
  assert.equal(ui.dv.found, null);
  assert.equal(ui.dv.editing, null);
  // Refused (an install is running): the selection stays, and the header shows the one in use.
  ui.dv.list = [
    {id: 'd0', name: 'Living Room Frame', active: true, addresses: []},
    {id: 'd2', name: 'Spare', active: false, addresses: []},
  ];
  ui.dv.sel = 'd0'; refuse = true;
  await ui.useDevice('d2');
  assert.equal(ui.dv.sel, 'd0');
  assert.equal($('devSel').value, 'd0');
''')


class HeaderLayout(unittest.TestCase):
    def test_the_devices_tab_explanation_wraps(self):
        # It was cut to one line with no way to read the rest.
        # More specific than the later .item .s rule: the old equal-specificity
        # rule passed this test while the browser still clipped the explanation.
        self.assertIn(".item.dev-problem .s { white-space: normal; overflow-wrap: anywhere; }", CSS)
        self.assertEqual(len(re.findall(r'<div class="item dev-problem" role="alert">', CONN_UI_SRC)), 2)

    def test_the_header_buttons_dont_give_way(self):
        # Refresh overhung the right edge at 1280 px: the pill (and the headset picker) shrink, not the buttons.
        header = between(PAGE, "<header>", "</header>")
        end = header[header.index('<div class="hdr-end">'):]
        for el in ('id="conn"', 'id="devSel"', 'id="battChip"', 'id="reportBtn"', 'id="refreshAll"'):
            self.assertIn(el, end)
        self.assertIn(".hdr-end > :not(.pill, .devsel) { flex: none; }", CSS)
        self.assertRegex(CSS, r"\.hdr-end \{[^}]*min-width: 0;[^}]*margin-left: auto;")


if __name__ == "__main__":
    unittest.main()
