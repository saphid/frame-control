"""Offline checks for the opt-in SteamVR bar shortcut."""
import sandbox  # noqa: F401
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_headset_shortcut as shortcut
from test_framey_textfield_browser import BROWSER, run_browser


class ShortcutTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith('linux') and BROWSER, 'Linux headless Chrome required')
    def test_shares_a_bar_with_an_existing_launcher_and_never_covers_a_full_bar(self):
        html = r'''<!doctype html><style>
        #bar{width:600px;height:60px;display:flex}#bar>*{flex-shrink:0}
        #other{position:relative}#other span{position:absolute;top:55px;opacity:0}
        </style><div id="bar"><span><img class="avatar"></span>
        <button id="other">Other launcher<span>Tooltip</span></button><button>Steam</button></div>
        <pre id="result">Pending</pre><script>
        const get=()=>document.getElementById('frame-control-dashboard-shortcut');
        const bar=document.getElementById('bar'), other=document.getElementById('other');
        const check=(ok,why)=>{if(!ok)throw Error(why);};
        const timers=[];
        window.setInterval=fn=>timers.push(fn);
        const update=()=>__INSTALL__;
        const remove=()=>__REMOVE__;
        try{
          check(!update() && get() && get().parentElement===bar,'button did not mount');
          const first=get();
          check(other.getBoundingClientRect().right<=first.getBoundingClientRect().left,'buttons overlap');
          first.click();
          check(update() && !update() && get()===first,'click must be consumed once');
          check(timers.length===1,'duplicate expiry timer');
          first.dataset.frameControlExpires='0';timers[0]();
          check(!get(),'expiry');
          update();remove();
          check(!get() && other.isConnected,'selective removal');
          other.style.width='570px';
          update();
          check(!get() && other.isConnected,'no room');
          other.id='frame-control-dashboard-shortcut';
          update();remove();
          check(get()===other,'unowned button removed');
          document.getElementById('result').textContent='PASS';
        }catch(e){document.getElementById('result').textContent=e.message;}
        </script>'''
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / 'bar.html'
            page.write_text(html.replace('__INSTALL__', shortcut.INSTALL).replace('__REMOVE__', shortcut.REMOVE))
            result = run_browser([BROWSER, '--headless', '--disable-gpu', '--no-first-run',
                                  '--user-data-dir=' + str(page.parent / 'profile'), '--dump-dom',
                                  page.as_uri() + '?vrOverlayKey=' + shortcut.BAR])
        self.assertEqual(result.returncode, 0, result.stderr[-1000:])
        self.assertIn('<pre id="result">PASS</pre>', result.stdout, result.stdout[:700])

    def test_opt_in_reconnect_click_disable_and_stop(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(shortcut, 'Page') as connect:
            flag = Path(temp) / 'bar-shortcut.enabled'
            focus = Mock()
            service = shortcut.Shortcut(flag, focus)
            page = connect.return_value.__enter__.return_value
            page.eval.side_effect = [shortcut.Fail('reload'), True, None, False, None]
            steps = iter([flag.touch, None, flag.unlink, flag.touch, service.stopped.set, None])
            def advance(_):
                step = next(steps)
                if step:
                    step()
            with patch.object(service.stopped, 'wait', side_effect=advance):
                service._run()
            self.assertEqual(connect.call_count, 3)
            connect.assert_called_with(overlay_key=shortcut.BAR)
            self.assertEqual([call.args[0] for call in page.eval.call_args_list],
                             [shortcut.INSTALL, shortcut.INSTALL, shortcut.REMOVE,
                              shortcut.INSTALL, shortcut.REMOVE])
            focus.assert_called_once_with()
            self.assertEqual(connect.return_value.__exit__.call_count, 3)
