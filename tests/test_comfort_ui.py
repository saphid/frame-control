"""Run the actual shared page's comfort renderer against a minimal DOM/bridge."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import pathlib
import shutil
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which('node'), 'Node exercises the shared page JS')
class ComfortUI(unittest.TestCase):
    def test_switch_seeds_history_without_replaying_recent_alerts(self):
        page = (ROOT / 'ui/index.html').read_text(encoding='utf-8')
        code = page[page.index('let comfortBusy ='):page.index('async function changeComfort(')]
        setup = r'''
const assert = require('node:assert/strict');
const elements = new Map(), notifications = [], toasts = [];
const $ = id => {
  if (!elements.has(id)) elements.set(id, {textContent:'',hidden:true,disabled:false,
    value:'30',defaultValue:'30',checked:true,defaultChecked:true,type:'number'});
  return elements.get(id);
};
const window = {frameApp:{notify:async message=>{notifications.push(message);}}};
const log = ()=>{}, toast = message=>toasts.push(message);
let devGen = 0;
const snapshot = (id, events=[]) => ({id,active:true,time:100,remaining:600,events});
const event = (id, message) => ({id,kind:'break',time:99,message});
'''
        checks = r'''
renderComfort(snapshot('a'));
if (SCENARIO === 'return_device') {
  devGen++;
  renderComfort(snapshot('b'));
}
const switched = SCENARIO !== 'same_device_new_session';
if (switched) devGen++;
const id = SCENARIO === 'same_session_id' || SCENARIO === 'return_device' ? 'a' : 'new';
const history = event('history', 'Recent history');
renderComfort(snapshot(id,[history]));
assert.match($('comfortEvents').textContent,/Recent history/,'history stays visible');
assert.equal(notifications.length,switched ? 0 : 1,'first new-headset snapshot must only seed history');
assert.equal(toasts.length,switched ? 0 : 1);
assert.equal($('comfortAnnouncement').textContent,switched ? '' : 'Recent history');
const fresh = event('fresh','New break');
renderComfort(snapshot(id,[history,fresh]));
assert.deepEqual(notifications,switched ? ['New break'] : ['Recent history','New break']);
assert.equal($('comfortAnnouncement').textContent,'New break');
renderComfort(snapshot(id,[history,fresh]));
assert.equal(notifications.filter(x=>x==='New break').length,1,'ordinary polls must not replay alerts');
'''
        for scenario in ('new_device', 'same_session_id', 'return_device', 'same_device_new_session'):
            with self.subTest(scenario=scenario):
                result = subprocess.run(['node', '-e', setup + f'const SCENARIO={scenario!r};\n' + code + checks],
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_late_status_cannot_overwrite_session_changes(self):
        page = (ROOT / 'ui/index.html').read_text(encoding='utf-8')
        api = page[page.index('let devGen ='):page.index('function setConn(')]
        comfort = page[page.index('let comfortBusy ='):page.index('// Show a destination now,')]
        setup = r'''
const assert = require('node:assert/strict');
const elements = new Map();
const $ = id => {
  const value = {sessionMinutes:'30',breakMinutes:'20',stillMinutes:'30'}[id] || '';
  if (!elements.has(id)) elements.set(id, {textContent:'',hidden:true,disabled:false,
    value,defaultValue:value,checked:true,defaultChecked:true,
    type:/Alert$/.test(id)?'checkbox':'number'});
  return elements.get(id);
};
const window = {connDevice:'one',frameApp:{notify:async()=>{notifications++;}}};
const UI_KEY = 'test', log = ()=>{}, toast = ()=>{}, setTimeout = ()=>{};
let online = true, notifications = 0;
const requests = [];
const fetch = (path, opts) => new Promise((resolve, reject) => {
  requests.push({body:JSON.parse(opts.body),resolve,reject});
});
const reply = (request, value) => request.resolve({ok:true,json:async()=>value});
const inactive = {id:'session',active:false,time:100,events:[]};
const active = {...inactive,active:true,remaining:1800,
  options:{minutes:30,breakMinutes:20,stillMinutes:30,batteryAlert:true,heatAlert:true}};
'''
        checks = r'''
(async()=>{
  const start = ACTION === 'start';
  renderComfort(start ? inactive : active);
  const pendingPoll = pollComfort();
  assert.equal(requests.length,1);
  const mutation = start ? $('comfortForm').onsubmit({preventDefault(){}})
                         : $('sessionCancel').onclick();
  assert.equal(requests[1].body.action,ACTION);
  const duringMutation = pollComfort();
  await duringMutation;
  assert.equal(requests.length,2,'no status request while a session change is pending');
  reply(requests[1],start ? active : inactive);
  await mutation;
  const expected = $('comfortStatus').textContent;
  if (FAIL) requests[0].reject(Error('late network failure'));
  else reply(requests[0],start ? inactive : active);
  await pendingPoll;
  assert.equal($('comfortStatus').textContent,expected,'old poll replaced the completed action');
  assert.equal($('sessionStart').disabled,start);
  assert.equal($('sessionCancel').disabled,!start);
  assert.equal(notifications,0);
  const next = pollComfort();
  assert.equal(requests.length,3,'polling resumes after the change');
  reply(requests[2],{...active,remaining:1200});
  await next;
  assert.match($('comfortStatus').textContent,/20 min/);
  // No older poll is running now: the mutation itself must suppress new polls.
  const failedCancel = $('sessionCancel').onclick();
  assert.equal(requests.length,4);
  await pollComfort();
  assert.equal(requests.length,4);
  requests[3].resolve({ok:false,status:500,json:async()=>({error:'Cancel failed'})});
  await failedCancel;
  assert.match($('comfortStatus').textContent,/20 min/);
  const recovery = pollComfort();
  reply(requests[4],inactive);
  await recovery;
  assert.equal($('sessionStart').disabled,false);
  // The shared api rejects old-headset answers; the comfort error path must
  // preserve the new headset's display rather than show "Switched headsets".
  const switchingPoll = pollComfort();
  devGen++;
  resetComfort();
  window.connDevice = 'two';
  $('comfortStatus').textContent = 'New headset';
  if (FAIL) requests[5].reject(Error('old headset transport failed'));
  else reply(requests[5],active);
  await switchingPoll;
  assert.equal($('comfortStatus').textContent,'New headset');
  const newHeadsetPoll = pollComfort();
  reply(requests[6],inactive);
  await newHeadsetPoll;
  assert.equal($('comfortStatus').textContent,'No session running.');
  // A current failure still appears and a later poll can recover.
  const currentFailure = pollComfort();
  requests[7].resolve({ok:false,status:500,json:async()=>({error:'Status failed'})});
  await currentFailure;
  assert.equal($('comfortStatus').textContent,'Session status unavailable: Status failed');
  const finalPoll = pollComfort();
  reply(requests[8],inactive);
  await finalPoll;
  assert.equal($('comfortStatus').textContent,'No session running.');
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        for action in ('start', 'cancel'):
            for fail in (False, True):
                with self.subTest(action=action, late_failure=fail):
                    constants = f"const ACTION = '{action}', FAIL = {str(fail).lower()};\n"
                    result = subprocess.run(['node', '-e', setup + constants + api + comfort + checks],
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_notification_failure_survives_poll_until_success(self):
        page = (ROOT / 'ui/index.html').read_text(encoding='utf-8')
        code = page[page.index('let comfortBusy ='):page.index('async function pollComfort()')]
        setup = r'''
const assert = require('node:assert/strict');
const elements = new Map();
const $ = id => {
  if (!elements.has(id)) elements.set(id, {textContent:'', hidden:true, disabled:false, type: 'number'});
  return elements.get(id);
};
let denied = 0;
let devGen = 0;
const window = {frameApp:{notify:async()=>{denied++;throw Error('permission denied');}}};
const log = ()=>{}, toast = ()=>{};
'''
        checks = r'''
(async()=>{
  const active = {id:'session-one',active:true,time:100,remaining:120,
    options:{minutes:2,breakMinutes:1,stillMinutes:1,batteryAlert:true,heatAlert:true},
    events:[{id:'event-one',kind:'battery',time:99,message:'Low battery'}]};
  renderComfort(active); // initial history must not replay even a fresh event
  assert.equal(denied,0);
  assert.equal($('comfortAnnouncement').textContent,'');
  active.events.push({id:'event-two',kind:'break',time:100,message:'Take a break'});
  renderComfort(active);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(denied,1);
  assert.equal($('comfortAnnouncement').textContent,'Take a break');
  assert.equal($('comfortNotificationStatus').hidden,false);
  assert.match($('comfortNotificationStatus').textContent,/notification settings/);
  renderComfort({...active,time:105}); // the next normal poll must not erase failure
  assert.equal($('comfortNotificationStatus').hidden,false);
  assert.equal($('sessionStart').disabled,true);
  assert.equal($('sessionMinutes').disabled,true);
  assert.equal($('sessionCancel').disabled,false);
  let requests=0;
  window.frameApp.notify=async()=>{requests++;};
  renderComfort({...active,time:106});
  assert.equal($('comfortAnnouncement').textContent,'Take a break');
  assert.equal(requests,0); // polling does not replay an already-seen event
  await localNotification('test',true);
  assert.equal($('comfortNotificationStatus').hidden,true);
  renderComfort({...active,active:false});
  assert.equal($('sessionStart').disabled,false);
  assert.equal($('sessionMinutes').disabled,false);
  assert.equal($('sessionCancel').disabled,true);
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
        result = subprocess.run(['node', '-e', setup + code + checks], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_finished_session_leaves_the_defaults(self):
        """A one-minute test session that has ended mustn't fill the form with 1 / 0 / 0."""
        page = (ROOT / 'ui/index.html').read_text(encoding='utf-8')
        code = page[page.index('let comfortBusy ='):page.index('async function pollComfort()')]
        setup = r'''
const assert = require('node:assert/strict');
const elements = new Map();
const $ = id => {
  // The form's own defaults, as in the page's HTML.
  const value = {sessionMinutes:'30', breakMinutes:'20', stillMinutes:'30'}[id] || '';
  if (!elements.has(id)) elements.set(id, {textContent:'', hidden:true, disabled:false, value, defaultValue:value,
    checked:true, defaultChecked:true, type: /Alert$/.test(id) ? 'checkbox' : 'number'});
  return elements.get(id);
};
const window = {frameApp:{notify:async()=>{}}};
const log = ()=>{}, toast = ()=>{};
let devGen = 0;
'''
        checks = r'''
renderComfort({id:'old', active:false, time:100, options:{minutes:1,breakMinutes:0,stillMinutes:0,batteryAlert:false,heatAlert:false},
  events:[{id:'old:1',kind:'finished',time:90,message:'Session ended'}]});
assert.equal($('sessionMinutes').value, '30');
assert.equal($('breakMinutes').value, '20');
assert.equal($('batteryAlert').checked, true);
assert.match($('comfortEvents').textContent, /Session ended/);
assert.notEqual($('comfortEvents').textContent, 'Session ended');  // it carries a time
renderComfort({id:'new', active:true, time:200, remaining:600, options:{minutes:45,breakMinutes:15,stillMinutes:20,batteryAlert:true,heatAlert:false}, events:[]});
assert.equal($('sessionMinutes').value, 45);  // a running session shows its own settings
assert.equal($('heatAlert').checked, false);
// The page stays open while that session ends: the next one starts from the defaults again.
renderComfort({id:'new', active:false, time:900, options:{minutes:45,breakMinutes:15,stillMinutes:20,batteryAlert:true,heatAlert:false},
  events:[{id:'new:1',kind:'finished',time:899,message:'Session ended'}]});
assert.equal($('sessionMinutes').value, '30');
assert.equal($('breakMinutes').value, '20');
assert.equal($('heatAlert').checked, true);
renderComfort({id:'new', active:false, time:905, options:{minutes:45}, events:[]});
$('sessionMinutes').value = '50';  // what's typed for the next session
renderComfort({id:'new', active:false, time:910, options:{minutes:45}, events:[]});
assert.equal($('sessionMinutes').value, '50');  // later polls leave it alone
'''
        result = subprocess.run(['node', '-e', setup + code + checks], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_poll_waits_while_the_frame_is_unreachable(self):
        page = (ROOT / 'ui/index.html').read_text(encoding='utf-8')
        start = page.index('async function pollComfort()')
        code = page[start:page.index('$("comfortForm").onsubmit', start)]
        js = r'''
const assert = require('node:assert/strict');
const el = {textContent: 'Checking session…'};
const $ = () => el;
let online = false, comfortBusy = false, comfortChanging = 0, comfortRevision = 0, devGen = 0, calls = 0, timers = 0;
const api = async () => { calls++; return {}; };
const renderComfort = () => {};
const setTimeout = () => { timers++; };
''' + code + r'''
(async () => {
  await pollComfort();
  assert.equal(calls, 0);  // no ssh attempt while the status check can't reach the Frame
  assert.match(el.textContent, /when the Frame is connected/);
  assert.equal(timers, 1);  // still scheduled, to resume when it's back
  online = true;
  await pollComfort();
  assert.equal(calls, 1);
  online = null;  // a status check that failed for another reason: keep polling
  await pollComfort();
  assert.equal(calls, 2);
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        result = subprocess.run(['node', '-e', js], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_idle_polling_stops_off_view_and_backs_off_when_hidden(self):
        page = (ROOT / 'ui/index.html').read_text(encoding='utf-8')
        start = page.index('async function pollComfort()')
        code = page[start:page.index('$("comfortForm").onsubmit', start)]
        js = r'''
const assert = require('node:assert/strict');
const el = {textContent: 'Checking session…'};
const $ = () => el;
let online = true, comfortBusy = false, comfortChanging = 0, comfortRevision = 0, devGen = 0;
let comfortActive = false, comfortHydrated = false, comfortTimer = null;
let comfortSession = null, comfortSeen = new Set();
const location = {hash: '#apps'};
const document = {hidden: false};
let calls = 0, scheduled = [], cleared = [], nextId = 1, reply = {active: false};
const api = async () => { calls++; return reply; };
const renderComfort = s => { comfortHydrated = true; comfortActive = !!s.active; };
const setTimeout = (fn, ms) => { const id = nextId++; scheduled.push({id, ms}); return id; };
const clearTimeout = id => { cleared.push(id); };
''' + code + r'''
(async () => {
  // Idle and off the comfort view: pollComfort() must NOT hit SSH or schedule timers.
  await pollComfort();
  assert.equal(calls, 0);
  assert.equal(scheduled.length, 0);

  // Status says comfortActive: false while off-view -> still zero SSH calls, shows idle text.
  syncComfortPolling({comfortActive: false});
  assert.equal(calls, 0);
  assert.equal(el.textContent, 'No session running.');

  // Status says comfortActive: true -> kicks off comfort poll and schedules 5 s timer.
  reply = {active: true};
  syncComfortPolling({comfortActive: true});
  await new Promise(setImmediate);
  assert.equal(calls, 1);
  assert.equal(comfortActive, true);
  assert.equal(scheduled.at(-1).ms, 5000);

  // Window hides while comfort session is active -> backs off to 30 s.
  document.hidden = true;
  handleComfortVisibility();
  assert.equal(scheduled.at(-1).ms, 30000);

  // Window returns while active -> polls immediately and restores 5 s cadence.
  document.hidden = false;
  handleComfortVisibility();
  await new Promise(setImmediate);
  assert.equal(calls, 2);
  assert.equal(scheduled.at(-1).ms, 5000);

  // Active session finishes while off-view -> stops scheduling further timers.
  const beforeFinish = scheduled.length;
  reply = {active: false};
  await pollComfort();
  assert.equal(calls, 3);
  assert.equal(comfortActive, false);
  assert.equal(scheduled.length, beforeFinish);
  assert.equal(comfortTimer, null);

  // Navigating to #comfort while idle -> hydrates immediately and polls every 5 s.
  location.hash = '#comfort';
  syncComfortForPage('comfort');
  await new Promise(setImmediate);
  assert.equal(calls, 4);
  assert.equal(scheduled.at(-1).ms, 5000);

  // Hiding window while idle on #comfort -> pauses timer completely.
  const activeTimer = comfortTimer;
  document.hidden = true;
  handleComfortVisibility();
  assert.equal(comfortTimer, null);
  assert.ok(cleared.includes(activeTimer));
  await pollComfort();
  assert.equal(calls, 4);

  // Returning to visible on #comfort -> resumes immediately.
  document.hidden = false;
  handleComfortVisibility();
  await new Promise(setImmediate);
  assert.equal(calls, 5);
  assert.equal(scheduled.at(-1).ms, 5000);

  // Navigating away from #comfort while idle -> cancels timer.
  const openTimer = comfortTimer;
  location.hash = '#apps';
  syncComfortForPage(null);
  assert.equal(comfortTimer, null);
  assert.ok(cleared.includes(openTimer));

  // Headset switch resets state and clears any running timer.
  comfortActive = true; comfortTimer = 99; comfortHydrated = true; comfortBusy = true;
  comfortSession = 'sess-1'; comfortSeen.add('evt-1');
  resetComfort();
  assert.equal(comfortActive, false);
  assert.equal(comfortHydrated, false);
  assert.equal(comfortBusy, false);
  assert.equal(comfortSession, null);
  assert.equal(comfortSeen.size, 0);
  assert.equal(comfortTimer, null);
  assert.ok(cleared.includes(99));
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        result = subprocess.run(['node', '-e', js], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_reset_comfort_clears_ui_and_inflight_poll_cannot_drop_new_headset(self):
        page = (ROOT / 'ui/index.html').read_text(encoding='utf-8')
        code = page[page.index('let comfortBusy ='):page.index('$("comfortForm").onsubmit')]
        js = r'''
const assert = require('node:assert/strict');
const elements = new Map();
const $ = id => {
  const value = {sessionMinutes:'30', breakMinutes:'20', stillMinutes:'30'}[id] || '';
  if (!elements.has(id)) elements.set(id, {textContent:'', hidden:true, disabled:false,
    value, defaultValue:value, checked:true, defaultChecked:true,
    type: /Alert$/.test(id) ? 'checkbox' : 'number'});
  return elements.get(id);
};
const window = {frameApp:{notify:async()=>{}}};
const location = {hash:'#comfort'};
const document = {hidden:false};
const log = ()=>{}, toast = ()=>{};
let online = true, devGen = 0;
const timers = new Map(), cleared = [];
let nextTimerId = 1;
const setTimeout = (fn, ms) => { const id = nextTimerId++; timers.set(id, {fn, ms}); return id; };
const clearTimeout = id => { cleared.push(id); timers.delete(id); };
const requests = [];
const api = () => new Promise((resolve, reject) => { requests.push({resolve, reject}); });
''' + code + r'''
(async () => {
  // R1: Populate Headset A active session state + UI, then switch headset while on #comfort.
  renderComfort({
    id: 'sess-a', active: true, time: 100, remaining: 900,
    options: {minutes: 45, breakMinutes: 10, stillMinutes: 15, batteryAlert: false, heatAlert: false},
    events: [{id: 'e1', kind: 'started', time: 95, message: 'Session started'}],
  });
  renderComfort({
    id: 'sess-a', active: true, time: 105, remaining: 840,
    options: {minutes: 45, breakMinutes: 10, stillMinutes: 15, batteryAlert: false, heatAlert: false},
    events: [
      {id: 'e1', kind: 'started', time: 95, message: 'Session started'},
      {id: 'e2', kind: 'break', time: 104, message: 'Take a break'},
    ],
  });
  assert.equal($('sessionMinutes').value, 45);
  assert.equal($('sessionMinutes').disabled, true);
  assert.equal($('batteryAlert').checked, false);
  assert.equal($('sessionStart').disabled, true);
  assert.equal($('sessionCancel').disabled, false);
  assert.match($('comfortEvents').textContent, /Take a break/);
  assert.equal($('comfortAnnouncement').textContent, 'Take a break');

  online = false;
  devGen++;
  resetComfort();
  assert.equal(comfortBusy, false);
  assert.equal(comfortActive, false);
  assert.equal(comfortHydrated, false);
  assert.equal(comfortSession, null);
  assert.equal(comfortSeen.size, 0);
  for (const id of ['sessionMinutes', 'breakMinutes', 'stillMinutes']) {
    assert.equal($(id).value, $(id).defaultValue, id);
    assert.equal($(id).disabled, false, id);
  }
  for (const id of ['batteryAlert', 'heatAlert']) {
    assert.equal($(id).checked, $(id).defaultChecked, id);
    assert.equal($(id).disabled, false, id);
  }
  assert.equal($('sessionStart').disabled, false);
  assert.equal($('sessionCancel').disabled, true);
  assert.equal($('comfortEvents').textContent, '');
  assert.equal($('comfortAnnouncement').textContent, '');
  assert.equal($('comfortStatus').textContent, 'Checking session…');
  assert.ok(comfortTimer !== null, 'resetComfort must re-trigger polling while #comfort is open');
  // Firing the scheduled poll while offline renders the offline message on #comfort.
  const offlineCb = timers.get(comfortTimer).fn;
  await offlineCb();
  assert.equal($('comfortStatus').textContent, 'Session status appears when the Frame is connected.');

  // R2: In-flight poll from Headset A cannot block or cancel active polling on Headset B.
  online = true;
  location.hash = '#apps';
  if (comfortTimer) { clearTimeout(comfortTimer); comfortTimer = null; }
  comfortActive = true;
  const pollA = pollComfort();
  assert.equal(requests.length, 1);
  assert.equal(comfortBusy, true);

  // Switch to Headset B while pollA is still in flight.
  devGen++;
  resetComfort();
  assert.equal(comfortBusy, false);
  assert.equal(comfortTimer, null);

  // Headset B has an active comfort session -> starts immediately despite pollA still pending.
  syncComfortPolling({comfortActive: true});
  assert.equal(requests.length, 2, 'Headset B poll must not be blocked by stale Headset A comfortBusy');
  assert.equal(comfortBusy, true);

  // Stale Headset A poll settles while Headset B poll is still in flight.
  requests[0].resolve({id: 'sess-a', active: false, time: 120, events: []});
  await pollA;
  assert.equal(comfortBusy, true, 'Headset A finally must not clear Headset B comfortBusy');
  assert.equal(comfortTimer, null, 'Headset A must return early without scheduling');

  // Headset B poll resolves -> active polling timer is scheduled for Headset B.
  requests[1].resolve({id: 'sess-b', active: true, time: 200, remaining: 600, events: []});
  await new Promise(setImmediate);
  assert.equal(comfortBusy, false);
  assert.equal(comfortActive, true);
  assert.ok(comfortTimer !== null);

  // Reverse race: Headset C finishes and schedules a timer, then an older Headset B poll rejects.
  const pollB = pollComfort();
  assert.equal(requests.length, 3);
  devGen++;
  resetComfort();
  syncComfortPolling({comfortActive: true});
  assert.equal(requests.length, 4);
  requests[3].resolve({id: 'sess-c', active: true, time: 300, remaining: 500, events: []});
  await new Promise(setImmediate);
  const timerC = comfortTimer;
  assert.ok(timerC !== null);
  requests[2].reject(Error('stale headset B failure'));
  await pollB;
  assert.equal(comfortTimer, timerC, 'stale poll rejection must not clear or replace Headset C timer');
  assert.equal(comfortActive, true);
})().catch(e => { console.error(e); process.exitCode = 1; });
'''
        result = subprocess.run(['node', '-e', js], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
