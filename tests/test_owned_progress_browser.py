"""Check the shipped Owned grid against its full render using fresh synthetic responses."""
import sandbox  # noqa: F401
import html
from pathlib import Path
import re
import sys
import tempfile
import unittest

from test_framey_textfield_browser import BROWSER, run_browser


@unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Needs Linux Chrome or Chromium')
class OwnedProgress(unittest.TestCase):
    def test_progress_and_invalidation(self):
        ui = Path(__file__).resolve().parents[1] / 'ui'
        source = (ui / 'index.html').read_text(encoding='utf-8')
        page = """<!doctype html><meta charset="utf-8">
            <meta http-equiv="Content-Security-Policy" content="img-src data:">
            <pre id="result">pending</pre><dialog id="steamDetail" open><div id="steamDetailActions"></div></dialog>"""
        page += re.search(r'<section id="getgames">.*?</section>', source, re.S)[0]
        page += '<script>' + (ui / 'store-ui.js').read_text(encoding='utf-8') + '</script>'
        page += r"""<script>
          const check = (ok, reason) => { if (!ok) throw Error(reason); };
          const games = Array.from({length:120}, (_,i)=>({id:i+1, name:'Game '+(i+1), sort:'game',
            installed:false, frame:i%4, lastPlayed:120-i, pct:0, status:0}));
          const data = {games, country:'XX', download:{appid:2, percent:1, paused:false, eta:0, bps:1}};
          const shared = {devGen:0}, dirty = {};
          let scheduled, pending, home;
          const app = FrameStoreUI.mount({shared, localStorage:null,
            api:async()=>pending || JSON.parse(JSON.stringify(data)),
            setTimeout:(fn,ms)=>{ scheduled=ms; return 1; }, clearTimeout:()=>{},
            hooks:{getTabDirty:()=>dirty,renderHome:()=>{home=app.gm.dl?.percent;}}});
          const {gm} = app;
          const card = () => gmGrid.firstElementChild;
          async function refresh(reuse) {
            const first=card(), old=gm.owned;
            await app.loadOwned();
            check((first===card())===reuse, 'unexpected reuse for '+JSON.stringify(data.download));
            check(gm.owned!==old && gm.results.every(g=>gm.byId.get(g.id)===g), 'stale records');
            const snapshot = () => {
              const clone=gmGrid.cloneNode(true);
              for (const bar of clone.querySelectorAll('.bar i')) bar.setAttribute('style',bar.style.width);
              return [clone.innerHTML,gmCount.textContent,gmChips.innerHTML,gmMore.hidden].join();
            };
            const actual=snapshot();
            app.renderChips(); app.filterGames(true);
            check(actual===snapshot(), 'different from full render');
          }
          async function run() {
            gm.detail=games[1];
            await refresh(false);
            gmMore.click();
            games[1].pct=27;
            Object.assign(data.download,{percent:27,eta:60,bps:3});
            await refresh(true);
            check(home===27 && gm.shown===96 && gmDl.textContent.includes('27%') &&
              steamDetailActions.textContent==='Downloading 27%' && scheduled===5000, 'progress or poll');
            const cover=card().querySelector('img');
            cover.dispatchEvent(new Event('error'));
            cover.dispatchEvent(new Event('error'));
            check(cover.hidden, 'failed artwork');
            await refresh(true);
            for (const change of [
              ()=>games[1].name='New <name>', ()=>games[1].status++, ()=>games[2].frame=3,
              ()=>games[3].installed=true, ()=>games.reverse(), ()=>games[0].lastPlayed=999,
              ()=>data.country='YY', ()=>data.download.paused=true, ()=>data.download.appid=3,
              ()=>games[0].extra=true, ()=>games.pop(), ()=>gmGrid.querySelector('button').disabled=true
            ]) { change(); await refresh(false); }
            let release;
            pending=new Promise(done=>{release=done;});
            const loading=app.loadOwned();
            gmQ.value='Game 10'; gmQ.dispatchEvent(new Event('input'));
            release(JSON.parse(JSON.stringify(data))); await loading;
            check(gm.results.length && gm.results.every(g=>g.name.includes('10')), 'pending search');
            pending=null;
            gmChips.querySelector('[data-f="3"]').click();
            data.download.percent=42;
            await refresh(true);
            check(!gm.results.some(g=>g.frame===3), 'rating filter');
            pending=Promise.reject(Object.assign(Error('offline'),{offline:true}));
            const before=card();
            await app.loadOwned();
            check(dirty.owned && scheduled===15000 && card()===before && !gmReload.disabled, 'retry');
            pending=null; await refresh(false);
            data.download=null; await refresh(false);
            check(!gmDl.textContent && !gmGrid.querySelector('.bar'), 'completion');
            pending=new Promise(done=>{release=done;});
            const old=app.loadOwned();
            shared.devGen++; app.clearOnSwitch(); gmGrid.replaceChildren();
            release(data); await old;
            check(!card() && !gm.owned && !gm.byId.size, 'late reply after switch');
            document.getElementById('result').textContent='passed';
          }
          run().catch(e=>document.getElementById('result').textContent=e.stack);
        </script>"""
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
