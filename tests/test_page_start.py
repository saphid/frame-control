"""A page doesn't act before it knows which headset it's on (frameStart in ui/index.html), and problem reports don't mix headsets up."""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "ui"))
import frame_devices  # noqa: E402
import frame_link  # noqa: E402
import frame_report  # noqa: E402
import server  # noqa: E402
from test_framey_textfield_browser import BROWSER, wait_browser_group  # noqa: E402


class Two(unittest.TestCase):
    """A server with two made-up headsets, A in use. Nothing connects."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.reg = frame_devices.Registry(Path(folder.name) / "devices.json")
        for patch in (mock.patch.object(frame_link, "ssh_g", lambda alias: ("192.0.2.9", "22", "x", False)),
                      mock.patch.object(frame_link.Link, "run", lambda self: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def link(self, headsets="AB"):
        self.ids = {n: self.reg.add_device("made-up-" + n, hosts=["192.0.2.1"])["id"] for n in headsets}
        if headsets:
            self.reg.set_active(self.ids["A"])
        link = frame_link.Link(self.reg, env_alias=None, mux_base=["false"], control=None,
                               apply=lambda alias, opts: None, explain=lambda *a: None)
        link.start()
        for target, name in ((server, "LINK"), (frame_report, "link")):
            patch = mock.patch.object(target, name, link)
            patch.start()
            self.addCleanup(patch.stop)
        return link


class FirstAnswer(Two):
    def test_the_first_answer_names_the_headset_before_any_attempt(self):
        link = self.link()
        self.assertEqual(server.connection_state()["device"]["id"], self.ids["A"])
        self.assertEqual(link.state["attempt"], 0)

    def test_it_names_one_with_no_headset_set_up(self):
        self.link("")
        self.assertEqual(server.connection_state()["device"]["id"], "alias-frame")

    def test_only_a_server_that_can_switch_marks_the_page(self):
        plain = (ROOT / "ui/index.html").read_bytes()
        with mock.patch.object(server, "LINK", None):  # on the headset, which also serves the phone apps
            self.assertEqual(server.index_page(), plain)
        self.link()
        self.assertEqual(server.index_page(), plain.replace(b"<body>", b"<body data-starting>"))
        self.assertEqual(server.index_page().count(b" data-starting>"), 1)


class ReportVersions(Two):
    def setUp(self):
        super().setUp()
        for patch in (mock.patch.dict(frame_report.frame, clear=True), mock.patch.object(server.frame_telemetry, "frame_seen")):
            patch.start()
            self.addCleanup(patch.stop)

    def read(self, during=lambda: None):
        def answer(**_):
            name = {v: k for k, v in self.ids.items()}[server.LINK.active_device()["id"]]
            during()
            return {"os": {"build": "BUILD-" + name, "version": "9." + name}}
        with mock.patch.object(server, "_read_status", answer):
            server.status({})

    def test_a_report_never_carries_another_headsets_versions(self):
        link = self.link()
        self.read()
        self.assertIn("SteamOS: BUILD-A (9.A)", frame_report.diagnostics())
        link.use(self.ids["B"])
        self.assertIn("SteamOS: unknown (not connected since start)", frame_report.diagnostics())
        self.read()
        self.assertIn("SteamOS: BUILD-B (9.B)", frame_report.diagnostics())

    def test_an_answer_that_crosses_a_switch_belongs_to_nobody(self):
        link = self.link()
        self.read(during=lambda: link.use(self.ids["B"]))
        self.assertIn("SteamOS: unknown", frame_report.diagnostics())
        link.use(self.ids["A"])
        self.assertIn("SteamOS: unknown", frame_report.diagnostics())

    def test_each_headsets_versions_are_kept(self):
        link = self.link()
        self.read()

        def switch_and_read_b():
            link.use(self.ids["B"])
            self.read()
        self.read(during=switch_and_read_b)  # an old answer from A that arrives after B's own
        self.assertIn("SteamOS: BUILD-B (9.B)", frame_report.diagnostics())
        link.use(self.ids["A"])
        self.assertIn("SteamOS: BUILD-A (9.A)", frame_report.diagnostics())

    def test_a_headset_saved_during_an_install_keeps_its_versions(self):
        """It was in use as just an ssh alias. Commands go to that until the install has ended, though its id is new."""
        link = self.link()
        with link.route_lock:
            link.routed_device = {**link.routed_device, "id": "alias-frame"}
        self.read()
        self.assertIn("SteamOS: BUILD-A (9.A)", frame_report.diagnostics())

    def test_on_the_headset_itself_its_own_versions_are_used(self):
        with mock.patch.object(server, "LINK", None), mock.patch.object(frame_report, "link", None), \
                mock.patch.object(server, "_read_status", lambda **_: {"os": {"build": "OWN", "version": "9"}}):
            server.status({})
            self.assertIn("SteamOS: OWN (9)", frame_report.diagnostics())

    def test_the_report_sent_has_the_versions_that_were_shown(self):
        link = self.link()
        self.read()
        shown = frame_report.diagnostics()
        link.use(self.ids["B"])
        self.read()
        for diagnostics, build in ((shown, "BUILD-A"), ("", "BUILD-B")):  # "": the person left them out
            with mock.patch.object(frame_report.frame_telemetry, "post") as post, \
                    mock.patch.object(frame_report.frame_telemetry, "record_sent"):
                frame_report.send({"title": "A made-up report", "message": "Nothing is wrong here.", "diagnostics": diagnostics})
            self.assertEqual(post.call_args[0][0][0]["properties"]["steamos"], build)


@unittest.skipUnless(shutil.which("node"), "Node runs the page code")
class PageCode(unittest.TestCase):
    def test_page_code(self):
        for file in ("page_start.cjs", "ui_modules.cjs"):  # the second starts the whole page
            run = subprocess.run(["node", "--test", str(ROOT / "tests" / file)], capture_output=True, text=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


# The page's own requests, with the time and the headset each names. The answer to /api/connection is held until __release.
WATCH = """<script>
const real = fetch.bind(window), sent = window.__sent = [], later = window.setTimeout.bind(window);
let release; const held = new Promise(done => release = done); window.__release = () => release();
window.setTimeout = (fn, ms, ...rest) => later(fn, ms === 3000 ? 60000 : ms, ...rest);  // a slow computer mustn't end the wait
window.__errors = []; addEventListener('error', e => __errors.push(e.message)); addEventListener('unhandledrejection', e => __errors.push(String(e.reason)));
window.fetch = async (url, o = {}) => {
  const p = new URL(url, location).pathname;
  if (p.startsWith('/api/connection')) await held;
  else if (p.startsWith('/api/')) sent.push([p, (o.headers || {})['X-Frame-Device'] || '']);
  return real(url, o);
};
</script>"""
DRIVE = """<script>(async () => {
  const wait = ms => new Promise(done => later(done, ms)), out = {};
  const until = async fn => { for (let i = 0; i < 400 && !fn(); i++) await wait(25); return !!fn(); };
  await wait(700);
  out.before = { inert: document.body.inert, sent: sent.slice(), note: getComputedStyle(document.body, '::after').visibility };
  const field = document.querySelector('input:not([type=checkbox])'); field.focus(); out.before.focus = document.activeElement === field;
  if (SWITCH) await real('/__switch');
  __release();
  out.started = await until(() => !document.body.inert);
  out.read = await until(() => sent.some(x => x[0] === '/api/status'));
  await wait(400);
  out.after = sent.slice(out.before.sent.length); out.errors = __errors;
  await real('/__done', { method: 'POST', body: JSON.stringify(out) });
})()</script>"""


@unittest.skipUnless(sys.platform.startswith("linux") and BROWSER, "Needs Linux Chrome or Chromium")
class WholePage(Two):
    """The shipped page and server in Chrome. No headset: every read of one fails."""

    def load(self, switch):
        link, done, got = self.link(), threading.Event(), []

        class Handler(server.Handler):
            def do_GET(handler):
                if handler.path == "/":
                    page = server.index_page().decode()
                    return handler.send_bytes(page.replace("<head>", "<head>" + WATCH, 1).replace(
                        "</body>", DRIVE.replace("SWITCH", json.dumps(switch)) + "</body>").encode(), "text/html; charset=utf-8")
                if handler.path == "/__switch":
                    link.use(self.ids["B"])
                    return handler.send_json({})
                return super().do_GET()

            def do_POST(handler):
                if handler.path != "/__done":
                    return super().do_POST()
                got.append(json.loads(handler.rfile.read(int(handler.headers["Content-Length"]))))
                handler.send_json({})
                done.set()

            def log_message(self, *args):
                pass

        with mock.patch.object(server, "ssh", side_effect=server.Failure("no headset in this test", 502)), \
                mock.patch.object(server.frame_host, "run_ssh", side_effect=OSError("no headset in this test")), \
                tempfile.TemporaryDirectory() as profile, \
                server.LoopbackServer(("127.0.0.1", 0), Handler) as httpd:
            httpd.daemon_threads = False  # leaving this waits for every request, and only then is the real ssh() back
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            chrome = subprocess.Popen([BROWSER, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={profile}",
                                       f"http://127.0.0.1:{httpd.server_address[1]}/"],
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            try:
                self.assertTrue(done.wait(60), "the page never reported")
            finally:
                os.killpg(chrome.pid, signal.SIGKILL)
                chrome.wait()
                wait_browser_group(chrome.pid)  # its children hold the profile folder
                httpd.shutdown()
                with link.cond:  # as when the app closes: no request waits for a connection or for news
                    link.stopped = True
                    link.cond.notify_all()
        return got[0]

    def check(self, switch, name):
        got = self.load(switch)
        before, after = got["before"], got["after"]
        self.assertTrue(before["inert"])
        self.assertFalse(before["focus"], "a field took the keyboard")
        self.assertEqual(before["note"], "visible", "it should say Loading by now")
        local = {"/api/" + name for name in ("host setup/status android/reports telemetry contact autosync meta queue search settings/artwork"
                                             " sources").split()}  # about this computer
        self.assertLessEqual({p for p, _ in before["sent"]}, local)
        self.assertTrue(got["started"] and got["read"])
        self.assertEqual({d for p, d in after if p not in local}, {self.ids[name]})
        self.assertEqual(got["errors"], [])

    def test_nothing_is_asked_before_the_page_knows_its_headset(self):
        self.check(False, "A")

    def test_after_a_switch_in_another_window_everything_goes_to_the_new_headset(self):
        self.check(True, "B")


if __name__ == "__main__":
    unittest.main()
