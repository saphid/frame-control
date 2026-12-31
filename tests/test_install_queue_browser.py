"""Drive the global install queue with synthetic replies and a manual poll clock."""
import sandbox  # noqa: F401
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Needs Linux Chrome or Chromium')
class InstallQueueBrowser(unittest.TestCase):
    def test_refresh_and_remove(self):
        ui = Path(__file__).resolve().parents[1] / 'ui'
        source = (ui / 'index.html').read_text(encoding='utf-8')
        panel = re.search(r'<section class="panel" id="installQueue" hidden>.*?</section>', source, re.S)
        script = (ui / 'store-ui.js').read_text(encoding='utf-8').replace('</script', r'<\/script')
        page = '''<!doctype html><meta charset="utf-8">
        <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'">
        <pre id="result">pending</pre><button id="outside">Other action</button>
        ''' + panel[0] + '<script>' + script + '''</script><script>
        const check = (ok, why) => { if (!ok) throw Error(why); };
        const shared = {devGen: 1}, timers = new Map(), reads = [], posts = [];
        let serial = 0, peakTimers = 0, outstanding = 0, peakReads = 0, attempts = 0;
        const app = FrameStoreUI.mount({shared, localStorage: null,
          api: (path, body) => new Promise((resolve, reject) => {
            check(path === '/api/queue', 'unexpected path');
            if (body) return posts.push({resolve, reject, body});
            attempts++;
            peakReads = Math.max(peakReads, ++outstanding);
            reads.push({
              resolve: data => { outstanding--; resolve(data); },
              reject: error => { outstanding--; reject(error); }
            });
          }),
          setTimeout(fn, ms) {
            check(ms === 2000, 'unexpected queue interval');
            timers.set(++serial, fn);
            peakTimers = Math.max(peakTimers, timers.size);
            return serial;
          },
          clearTimeout: id => timers.delete(id)
        });
        function poll() {
          check(timers.size === 1, 'expected one poll');
          const [[id, fn]] = timers;
          timers.delete(id);
          fn();
          return reads.shift();
        }
        function refresh() {
          app.loadQueue();
          return reads.shift();
        }
        async function reply(read, ...jobs) {
          read.resolve({jobs});
          await Promise.resolve();
        }
        const running = {job:'a', label:'Copy', queued:false, percent:1};
        const first = {job:'b', label:'Same title', queued:true};
        const last = {...first, job:'c'};
        const button = id => queueList.querySelector('[data-unqueue="'+id+'"]');
        async function exercise() {
          const startup = refresh();
          await reply(refresh(), running, first, last);
          const target = button('c');
          target.focus();
          await reply(poll(), running, first, last);
          check(target === document.activeElement, 'unchanged poll dropped focus');
          await reply(startup);
          check(!installQueue.hidden && queueCount.textContent === '3', 'late startup hid jobs');
          await reply(refresh(), {...running, percent:23}, last, first);
          check(document.activeElement === button('c') && queueList.textContent.includes('23%'),
                'progress or reorder lost focused job');
          document.activeElement.click();
          check(posts.length === 1 && posts[0].body.action === 'remove' && posts[0].body.job === 'c',
                'wrong removal');
          await reply(poll(), running, first, last);
          check(button('c').disabled && !button('b').disabled, 'pending state lost or misplaced');
          button('c').click();
          check(posts.length === 1, 'duplicate removal');
          posts.shift().reject(Error('offline'));
          await Promise.resolve();
          reads.shift().reject(Error('still offline'));
          await Promise.resolve();
          check(!button('c').disabled, 'failed removal blocked retry');

          button('c').click();
          const beforeRemove = poll();
          posts.shift().resolve({message:'Removed'});
          await Promise.resolve();
          reads.shift().reject(Error('offline'));
          await reply(beforeRemove, running, first, last);
          check(!button('c') && queueCount.textContent === '2', 'removed job came back');
          await reply(poll(), running, first);
          button('b').click();
          await reply(refresh(), {...first, queued:false});
          posts.shift().reject(Error('already running'));
          await Promise.resolve();
          await reply(reads.shift(), {...first, queued:false});
          check(!button('b') && queueList.textContent.includes('Installing'), 'promotion rolled back');

          outside.focus();
          const older = refresh(), newer = refresh();
          newer.reject(Error('offline'));
          await reply(older, running, first);
          check(button('b') && document.activeElement === outside, 'failure blocked progress or stole focus');
          const stalled = poll(), slow = poll();
          const beforeStall = attempts;
          for (let i = 0; i < 100; i++) poll();
          check(attempts === beforeStall && outstanding === 2 && peakReads === 2,
                'stalled polls accumulated requests');
          await reply(slow, running, first, last);
          check(button('c'), 'slow replies starved');
          await reply(poll(), running);
          await reply(stalled, running, first);
          check(queueCount.textContent === '1' && outstanding === 0, 'out-of-order regression');

          const oldEmpty = poll(), blocked = poll(), manual = refresh();
          check(manual && outstanding === 3, 'stalled polls blocked explicit recovery');
          for (let i = 0; i < 20; i++) refresh();
          check(outstanding === 3 && !reads.length, 'refresh burst exceeded capacity');
          await reply(oldEmpty);
          check(timers.size === 1 && reads.length === 1 && outstanding === 3,
                'late empty lost the coalesced refresh');
          await reply(reads.shift(), running, first);
          const resumed = poll();
          check(resumed && outstanding === 3, 'recovered slot stopped polling');
          await reply(manual);
          check(button('b') && timers.size === 1, 'late manual reply stopped new work');
          await reply(resumed, running);
          await reply(blocked);
          check(!installQueue.hidden && outstanding === 0, 'stalled read rolled back recovery');
          const previousDevice = poll(), oldPoll = poll(), oldStart = refresh();
          check(outstanding === 3, 'expected saturated queue before switch');
          shared.devGen++;
          app.clearOnSwitch();
          for (let i = 0; i < 10; i++) poll();
          check(outstanding === 3 && !reads.length, 'switch exceeded queue capacity');
          await reply(previousDevice);
          check(!installQueue.hidden, 'old device drained the queue');
          const current = reads.shift() || poll();
          check(current && outstanding === 3, 'stalled old device blocked recovery');
          await reply(current, running, first);
          await reply(oldStart);
          await reply(oldPoll);
          check(button('b') && !outstanding, 'late replies replaced new device state');
          const empty = poll();
          poll().reject(Error('offline'));
          await reply(empty);
          check(timers.size === 1, 'older empty response cancelled retry');
          await reply(poll(), running);
          const late = poll();
          await reply(refresh());
          await reply(late, running);
          check(installQueue.hidden && !queueList.children.length && !queueCount.textContent &&
                !timers.size, 'empty queue restarted');
          const slowDrain = refresh(), inFlight = poll();
          await reply(slowDrain);
          check(!timers.size, 'slow empty reads kept starting new polls');
          await reply(inFlight, running);
          check(!installQueue.hidden && timers.size === 1, 'newer jobs stopped polling');
          await reply(poll());
          check(!timers.size && peakTimers === 1, 'extra timers');
          const pending = refresh(), delayed = poll(), explicit = refresh();
          refresh();
          app.destroy();
          check(outstanding === 3 && !timers.size, 'destroy left a poll armed');
          await reply(pending, running);
          delayed.reject(Error('offline'));
          await reply(explicit, running);
          check(installQueue.hidden && !timers.size && !reads.length && !posts.length &&
                !outstanding && peakReads === 3, 'work after destroy');
        }
        exercise().then(() => document.getElementById('result').textContent = 'pass',
                        e => document.getElementById('result').textContent = e.stack);
        </script>'''
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'queue.html'
            path.write_text(page, encoding='utf-8')
            run = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run', '--disable-background-networking',
                               '--user-data-dir=' + str(Path(folder) / 'profile'), '--dump-dom', path.as_uri()])
        self.assertEqual(run.returncode, 0, run.stderr[-1000:])
        result = re.search(r'<pre id="result">([^<]*)</pre>', run.stdout)
        self.assertIsNotNone(result, run.stderr[-1000:])
        self.assertEqual(html.unescape(result[1]), 'pass')
