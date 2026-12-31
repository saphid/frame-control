"""Exercise the Meta library's delegated buttons and the shipped job loop."""
import sandbox  # noqa: F401
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Needs Linux Chrome or Chromium')
class MetaProgress(unittest.TestCase):
    def run_scenario(self, scenario):
        ui = Path(__file__).resolve().parents[1] / 'ui'
        source = (ui / 'index.html').read_text(encoding='utf-8')
        panel = re.search(r'<section class="panel" id="metaLib">.*?</section>', source, re.S)[0]
        jobs = source[source.index('const installing = new Set(), queued = new Set();'):
                      source.index('async function runTransferJob(')]
        page = """<!doctype html><meta charset="utf-8">
          <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">
          <pre id="result">pending</pre><span id="jobs"><span id="jobsText"></span></span>"""
        page += panel + '<script>' + (ui / 'store-ui.js').read_text(encoding='utf-8') + '</script>'
        page += r"""<script>
        async function exercise() {
          const $ = id => document.getElementById(id), list = $('metaApps'), bar = $('metaProgress');
          const check = (ok, why) => { if (!ok) throw Error(why); };
          const shared = {devGen:1}, timers = [], requests = [], notices = [];
          const log = () => {}, toast = msg => notices.push(msg), renderHome = () => {}, loadQueue = () => app.loadQueue();
          const flush = () => new Promise(resolve => window.setTimeout(resolve, 0));
          function setTimeout(fn, ms) { check(ms === 1500, 'poll interval'); timers.push(fn); }
          JOB_LOOP
          const apps = ['1','2','3','4','1'].map((id,i) => ({
            id, title:'Example '+i, package:'org.example.app'+(i === 1 ? 0 : i)
          }));
          let reply, polled, inventory, release, inventoryReads = 0;
          let failStart = false, recoverLibrary;
          async function api(url, body) {
            if (url === '/api/meta' && !body) return {connected:true};
            if (url === '/api/meta?library=1' && recoverLibrary) return recoverLibrary();
            if (url.startsWith('/api/meta?library=1')) return {connected:true, apps:structuredClone(apps)};
            if (url === '/api/meta') {
              requests.push(body);
              if (failStart) { failStart = false; throw Error('Start failed'); }
              return {job:body.app || 'test', queued:body.action === 'install'};
            }
            if (url === '/api/queue') return {jobs:[]};
            if (url === '/api/android') { inventoryReads++; return inventory; }
            polled = url;
            return reply;
          }
          const app = FrameStoreUI.mount({api, runJob, installing, queued, shared, localStorage:null, confirm:()=>true});
          const rows = list.children, buttons = i => rows[i].querySelectorAll('[data-meta-install]');
          const busy = (i, waiting) => buttons(i).length === 2 && [...buttons(i)].every(b=>b.disabled)
            && rows[i].textContent.includes('Queued') === waiting;
          async function tick(id, value) {
            reply = {queued:false, message:'Example update', ...value}; polled = null;
            timers.shift()(); await flush();
            check(polled === '/api/job?id='+id, 'expected job '+id);
          }
          await app.loadMeta();
          SCENARIO
          app.destroy();
        }
        const result = document.getElementById('result');
        exercise().then(() => result.textContent = 'passed', e => result.textContent = e.stack);
        </script>""".replace('JOB_LOOP', jobs).replace('SCENARIO', scenario)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'fixture.html'
            path.write_text(page, encoding='utf-8')
            run = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                               '--user-data-dir=' + str(Path(folder) / 'profile'), '--virtual-time-budget=12000',
                               '--dump-dom', path.as_uri()])
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        result = re.search(r'<pre id="result">([^<]*)</pre>', run.stdout)
        self.assertIsNotNone(result, run.stderr[-2000:])
        self.assertEqual(html.unescape(result.group(1)), 'passed')

    def test_progress_and_refresh(self):
        self.run_scenario(r"""
          buttons(0)[0].click(); await flush();
          const other = buttons(3)[1]; other.focus();
          await tick(1, {queued:true});
          check(busy(0,true) && busy(4,true) && !buttons(1)[0].disabled && bar.hidden, 'queue by ID');
          const waiting = rows[0];
          await tick(1, {queued:true});
          check(rows[0] === waiting && document.activeElement === other, 'waiting focus and row');
          await tick(1, {stage:'Copy', percent:10});
          check(busy(0,false) && busy(4,false) && !bar.hidden && bar.value === 10, 'dequeue');
          const running = rows[0];
          await tick(1, {stage:'Verify', percent:60});
          check(rows[0] === running && document.activeElement === other && bar.value === 60 &&
            $('metaState').textContent === 'Example 0: Verify', 'steady progress and focus');

          buttons(2)[1].click(); await flush();
          await tick(1, {percent:80});
          check(busy(2,true) && requests[1].test && !requests[0].test, 'concurrent install and test');
          await tick(3, {queued:true});
          check(bar.dataset.owner === 'meta:1' && bar.value === 80, 'queued job took progress');
          inventory = new Promise(resolve => { release = resolve; });
          buttons(1)[1].focus();
          await tick(1, {done:true, result:{message:'Result <one>'}});
          check([0,1].every(i=>rows[i].textContent.includes('Result <one>')) &&
            !rows[4].textContent.includes('Result <one>') && !buttons(4)[1].disabled &&
            document.activeElement === buttons(1)[1] && busy(2,true), 'provisional result by package');
          release({apps:[apps[0]]}); await flush();
          check(inventoryReads === 1 && buttons(1)[0].textContent === 'Install again' && busy(2,true), 'inventory refresh');
          apps.reverse(); apps[0].incompatible = 'New constraint';
          await app.loadMeta(true);
          await tick(3, {percent:20});
          check(!buttons(0).length && busy(2,false) && bar.dataset.owner === 'meta:3', 'reordered library');
          inventory = {apps:[apps[4]]};
          await tick(3, {done:true, result:{message:'Installed', test:{message:'Passed'}}});
          check(bar.hidden && rows[2].textContent.includes('Passed') && !buttons(2)[1].disabled, 'test result');
          rows[4].querySelector('[data-meta-test]').click(); await flush();
          await tick('test', {done:true, result:{message:'Retested'}});
          check(requests[2].action === 'test' && requests[2].package === apps[4].package &&
            rows[3].textContent.includes('Retested'), 'delegated Test again');

          buttons(1)[0].click(); await flush();
          await tick(4, {percent:15});
          inventory = new Promise(resolve => { release = resolve; });
          const old = app.loadAndroid();
          shared.devGen++; app.clearOnSwitch();
          release({apps:[apps[4]]}); await old;
          await tick(4, {percent:30});
          check(!list.textContent.includes('On the Frame'), 'old device inventory');
          inventory = {apps:[]};
          apps.splice(1,1);
          await tick(4, {done:true, cancelled:true});
          check(rows.length === 4 && !$('metaApps').querySelector('[data-meta-install="4"]'), 'cancel reload');
          buttons(1)[0].click(); await flush();
          await tick(3, {done:true, error:'Job failed'});
          check(notices.some(m=>m.includes('Job failed')) && !buttons(1)[0].disabled && !timers.length, 'error cleanup');
        """)

    def test_failed_start_during_another_install(self):
        for action in (0, 1):
            with self.subTest(action=action):
                self.run_scenario(r"""
          inventory = {apps:[]};
          buttons(2)[0].click(); await flush();
          await tick(3, {stage:'Copy', percent:10});
          const action = ACTION;
          failStart = true;
          recoverLibrary = () => new Promise((resolve, reject) => { release = reject; });
          buttons(3)[action].click(); await flush();
          check(release && buttons(3)[action].disabled && notices.some(m=>m.includes('Start failed')), 'pending recovery');
          await tick(3, {stage:'Copy', percent:20});
          check(busy(2,false) && bar.value === 20 && [...buttons(3)].every(b=>!b.disabled), 'retry while recovering');
          buttons(3)[action].click(); await flush();
          check(requests.length === 3 && requests[2].app === '4' && requests[2].test === !!action, 'retry target');
          release(Error('Library unavailable')); await flush();
          check(busy(3,true) && busy(2,false), 'retry survives failed recovery');
          await tick(3, {done:true, result:{message:'First installed'}});
          await tick(4, {done:true, result:{message:'Retry installed'}});
          check(!timers.length && rows[3].textContent.includes('Retry installed'), 'retry completion');
        """.replace('ACTION', str(action)))

    def test_queue_badge_after_overlapping_retest(self):
        for test_row, failed in ((2, False), (2, True), (3, False)):
            with self.subTest(test_row=test_row, failed=failed):
                self.run_scenario(r"""
          inventory = {apps:[apps[2], apps[3]]};
          await app.loadAndroid();
          const testRow = TEST_ROW, failed = FAILED;
          const hasBadge = () => rows[2].textContent.includes('Queued');
          // Test again is still available before the first Install again poll.
          buttons(2)[0].click(); await flush();
          rows[testRow].querySelector('[data-meta-test]').click(); await flush();
          check(requests[0].app === '3' && requests[1].package === apps[testRow].package, 'job targets');
          await tick(3, {queued:true});
          check(busy(2,true), 'initial queued install');
          await tick('test', failed ? {done:true, error:'Retest failed'} : {done:true, result:{message:'Retested'}});
          await tick(3, {queued:true});
          check($('jobsText').textContent === '1 queued' && bar.hidden, 'install still waiting');
          const waiting = hasBadge();
          $('metaRefresh').click(); await flush();
          check(hasBadge(), 'refresh while queued');
          await tick(3, {stage:'Copy', percent:30});
          check(!bar.hidden && bar.value === 30 && $('jobsText').textContent === '1 install running', 'copy started');
          const running = hasBadge();
          await tick(3, {done:true, result:{message:'Installed'}});
          check(waiting && !running, 'Queued badge while waiting: '+waiting+', while copying: '+running);
        """.replace('TEST_ROW', str(test_row)).replace('FAILED', str(failed).lower()))
