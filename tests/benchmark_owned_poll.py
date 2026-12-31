"""Run python -B tests/benchmark_owned_poll.py BASE_DIR CANDIDATE_DIR [repetitions].

Requires Playwright and Chrome. Each JSON row gives the case (owned, shown,
fake delay ms, throttle rate, inline artwork), wall and parse ms, and the
slightly wider CDP TaskDuration delta in ms. Cold is the first load on this
page and repeats across its three rows. Images without inline art fail by CSP.
"""
import json
from pathlib import Path
import re
import sys

from playwright.sync_api import sync_playwright


SETUP = r"""async ([n,depth,delay,images]) => {
  const $ = id => document.getElementById(id);
  SCROLL_FUNCTIONS
  const games = Array.from({length:n}, (_,i) => {
    const name = (i%3 ? 'Orchid' : 'Comet')+' Journey '+((i*7919)%n);
    const image = images ? 'data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=' : undefined;
    return {id:i+1,name,sort:name.toLowerCase(),frame:i%4,installed:i<20,status:0,pct:0,deck:i%4,
      minutes:i%5?0:i,lastPlayed:i%5?0:i,vr:i%7===0,vrOnly:false,size:0,image};
  });
  const expected = games.slice(20).sort((a,b)=>b.lastPlayed-a.lastPlayed||a.sort.localeCompare(b.sort));
  const id = expected[depth-3].id;
  const packets = [23,24,25].map(percent => {
    if (percent===25) expected[0].name += ' updated';
    return JSON.stringify({games,country:'XX',download:{appid:id,state:1,paused:false,install:true,percent,eta:0,bps:3000}});
  });
  let index=0, scheduled, calls=0, parse, y;
  const api = async path => {
    if (path!=='/api/steam/owned') throw Error(path);
    calls++;
    if (delay) await new Promise(done=>setTimeout(done,delay));
    const start=performance.now();
    const response=JSON.parse(packets[index]);
    parse=performance.now()-start;
    return response;
  };
  const app = FrameStoreUI.mount({api, localStorage:null, scroller, scrollToY,
    shared:{state:{games:games.slice(0,20).map(g=>({appid:g.id}))}},
    setTimeout:(fn,ms)=>{scheduled=ms;return 1},clearTimeout:()=>{}});
  window.measure = async i => {
    index=i;
    const previous=app.gm.owned, before=calls;
    const start=performance.now();
    await app.loadOwned();
    const height=gmGrid.offsetHeight;
    const wall=performance.now()-start;
    if (!height || calls!==before+1 || previous?.[0]===app.gm.owned[0]) throw Error('missing refresh');
    return {wall,parse};
  };
  window.verify = () => {
    const cards=[...gmGrid.children], pct=(23+index)+'%';
    if ((images && gmGrid.querySelector("img[hidden]")) || !y || Math.abs(scroller().scrollTop-y)>1 || cards.length!==depth || cards.some((c,i)=>{
      const g=expected[i], name=i===0 && index!==2 ? g.name.replace(' updated','') : g.name;
      return c.querySelector('.t').textContent!==name || app.gm.byId.get(g.id)!==app.gm.results[i] ||
        (g.id!==id && +c.querySelector('[data-gm=install]')?.dataset.id!==g.id);
    }) || gmCount.textContent!==(n-20).toLocaleString()+' of '+n.toLocaleString()+' owned' ||
      !gmDl.textContent.includes(pct) || !cards[depth-3].querySelector('.row .tag').textContent.includes(pct) ||
      cards[depth-3].querySelector('.bar i').style.width!==pct || scheduled!==5000) throw Error('bad output');
  };
  const cold=await measure(0);
  for(let i=48;i<depth;i+=48) gmMore.click();
  scrollToY(scroller().scrollHeight);
  y=scroller().scrollTop;
  verify();
  return {cold,bytes:packets[0].length,nodes:gmGrid.querySelectorAll('*').length};
}"""


def run(browser, checkout, case, rep):
    ui = checkout / 'ui'
    html = (ui / 'index.html').read_text(encoding='utf-8')
    section = re.search(r'<section id="getgames">.*?</section>', html, re.S)[0]
    scroll = '\n'.join(re.findall(r'^function (?:scroller|scrollToY)\(.*$', html, re.M))
    n, depth, delay, throttle, images = case
    page = browser.new_page(locale='en-US', viewport={'width': 1366, 'height': 850})
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.set_content('<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
                     'img-src data:; style-src \'unsafe-inline\'; script-src \'unsafe-inline\'">'
                     '<div id="scroll"><main><div class="page on" data-page="games">'+section+'</div></main></div>')
    page.add_style_tag(content=re.sub(r'@font-face[^}]+}', '', (ui / 'app.css').read_text(encoding='utf-8')))
    page.add_script_tag(path=ui / 'store-ui.js')
    session = page.context.new_cdp_session(page)
    session.send('Emulation.setCPUThrottlingRate', {'rate': throttle})
    session.send('Performance.enable', {'timeDomain': 'threadTicks'})

    def cpu_ms():
        return next(x['value'] for x in session.send('Performance.getMetrics')['metrics']
                    if x['name'] == 'TaskDuration') * 1000

    meta = page.evaluate(SETUP.replace('SCROLL_FUNCTIONS', scroll), [n, depth, delay, images])
    for i, action in enumerate(('same', 'progress', 'rename')):
        page.evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(()=>r(true))))')
        start = cpu_ms()
        result = page.evaluate('i=>measure(i)', i)
        cpu = cpu_ms() - start
        page.evaluate('verify()')
        assert not errors, errors
        print(json.dumps(dict(checkout=checkout.name, rep=rep, case=case, action=action,
                              cpu=cpu, **meta, **result)), flush=True)
    page.close()


if __name__ == '__main__':
    roots = list(map(Path, sys.argv[1:3]))
    cases = [(120, 48, 0, 1, True), (1200, 48, 0, 1, True), (1200, 480, 0, 1, True),
             (10000, 480, 0, 1, True), (1200, 480, 0, 1, False), (1200, 48, 150, 1, True),
             (1200, 48, 0, 4, True)]
    with sync_playwright() as p:
        browser = p.chromium.launch(channel='chrome', chromium_sandbox=True)
        print(browser.version, file=sys.stderr)
        for rep in range(int(sys.argv[3]) if len(sys.argv)>3 else 5):
            for case in cases:
                for root in roots[::1 if rep%2==0 else -1]:
                    run(browser, root.resolve(), case, rep)
        browser.close()
