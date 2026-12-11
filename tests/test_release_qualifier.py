"""scripts/release-qualifier.py against the fake gh (tests/fakegh) and a scripted
headset in the fake ssh (tests/fakessh, host mode "headset"). Nothing here talks
to GitHub or a headset.

The tag checkout the qualifier clones is a small git repository holding the real
release scripts. Its tests/smoke/frame_smoke.py runs the real smoke module's
main(): its shared lock, its read-only preflight and its lock release go through
the fake ssh. Only the title install/launch/remove steps are replaced by a
canned result, chosen with FAKE_SMOKE. Its installer audit copies a prepared
report, since tests/test_audit_release_assets.py covers the real audit.
"""
import sandbox  # noqa: F401  (first: keeps tests off real data and services)
import hashlib
import json
import os
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from test_publish_release import asset_audit, draft

ROOT = Path(__file__).resolve().parent.parent
QUALIFIER = ROOT / "scripts" / "release-qualifier.py"
COPIED = ("publish-release.sh", "verify-release-gates.py", "verify-frame-smoke-result.py",
          "release-checksums.py", "verify-release-asset-audit.py", "release-safety-note.md",
          "frame-smoke.sh", "verify-release-qualified.py")

SMOKE_SHIM = r'''"""Test stand-in: the real frame_smoke.main() with canned title steps.

Imported as frame_smoke (the qualifier releases a stranded lock that way), it
offers the real module's release_lock.
"""
import importlib.util, json, os, sys, time
from pathlib import Path
_spec = importlib.util.spec_from_file_location(
    "real_frame_smoke", os.path.join(os.environ["QUALIFIER_REAL_SMOKE"], "frame_smoke.py"))
frame_smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(frame_smoke)
release_lock = frame_smoke.release_lock

frame_smoke.ROOT = Path(__file__).resolve().parent.parent.parent
STEPS = ["cleanup: leftovers from earlier runs", "devkit service: properties.json", "status"] + [
    f"{kind}: {action}" for kind in ("arm64", "x86_64", "exe")
    for action in ("install", "launch", "remove")] + ["cleanup: everything this run installed"]


def run_smoke(args, before):
    mode = os.environ.get("FAKE_SMOKE", "pass")
    headset = Path(os.environ["FAKESSH_DIR"]) / "headset"
    (headset / "smoke-started").write_text(mode)
    if mode == "hang":
        time.sleep(600)
    if mode == "error":
        # What os_release() does when its ssh fails: no "==> N passed" line.
        raise RuntimeError("ssh frame: connection lost")
    if mode == "strand":
        # A smoke that wrongly believes it released its lock.
        frame_smoke.release_lock = lambda token: True
    if mode == "release-fails":
        # Its one release call fails, as a dropped connection does.
        frame_smoke.release_lock = lambda token: False
    if mode == "deaf":
        # Ignores the qualifier's SIGINT, so only SIGKILL stops it.
        import signal
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        time.sleep(600)
    if mode == "stuck-hang":
        # Its lock cannot be removed (read-only on the headset); then it hangs.
        (headset / "frame-test.lock").chmod(0o555)
        time.sleep(600)
    steps = [{"step": name, "ok": True} for name in STEPS]
    if mode == "fail":
        steps[6].update(ok=False, error="AssertionError: fc_smoke_x86_64 is not in the title list after installing")
    if mode == "steam-signed-out":
        # What a signed-out Steam does to the first cleanup, and what its log then says.
        steps[0].update(ok=False, error="AssertionError: Steam client sync of devkit games failed:")
        with open(headset / "home/.local/share/Steam/logs/connection_log.txt", "a") as log:
            log.write("[2026-12-10 15:36:34] [Logged Off, 0, 0] [U:1:42] Sending "
                      "SteamServerConnectFailure_t Access Denied Do not reconnect\n")
    for step in steps:
        print(("  ok   " if step["ok"] else "  FAIL ") + step["step"]
              + ("" if step["ok"] else ": " + step["error"]), flush=True)
    passed = sum(step["ok"] for step in steps)
    frame_smoke.RESULTS.mkdir(exist_ok=True)
    out = frame_smoke.RESULTS / "result.json"
    out.write_text(json.dumps({"simulated": False, "source": frame_smoke.source_revision(),
                               "preflight": before, "passed": passed, "skipped": 0,
                               "failed": len(steps) - passed, "lock_released": False,
                               "steps": steps}))
    # The real run_smoke's last line before main() releases the lock.
    print(f"==> {passed} passed, 0 skipped, {len(steps) - passed} failed on build test; results in {out}")
    return (0 if passed == len(steps) else 1), out


if __name__ == "__main__":
    frame_smoke.run_smoke = run_smoke
    sys.exit(frame_smoke.main())
'''

AUDIT_STUB = r'''"""Test stand-in for the installer audit: copies $FAKE_AUDIT_REPORT."""
import os, shutil, sys
if os.environ.get("FAKE_AUDIT") == "download-502":
    sys.exit("asset audit failed: download failed for SHA256SUMS: gh: HTTP 502: Bad Gateway")
if os.environ.get("FAKE_AUDIT") == "fail":
    sys.exit("asset audit failed: Frame-Control-linux-x86_64.AppImage size differs")
shutil.copyfile(os.environ["FAKE_AUDIT_REPORT"], sys.argv[sys.argv.index("--report") + 1])
'''

SIGNED_IN = ("[2026-12-11 11:43:33] [Logged On, 4, 407] [U:1:42] RecvMsgClientLogOnResponse() : "
             "processing complete\n"
             "[2026-12-11 11:44:00] [Logged Off, 0, 0] [U:1:0] ConnectionDisconnected() : 'Failure'\n")
SIGNED_OUT = ("[2026-12-09 10:00:00] [Logged On, 4, 407] [U:1:42] RecvMsgClientLogOnResponse()\n"
              "[2026-12-10 15:36:34] [Logged Off, 4, 0] [U:1:42] ConnectionDisconnected('Disconnected "
              "By Remote Host') : 'Access Denied'\n")
STANDBY = {"activity": 3, "proximity": [2.3125], "battery": [88]}


def published(tag="v9.8.6", rid=41):
    release = draft(tag_name=tag, name="Frame Control " + tag[1:], rid=rid)
    release["draft"] = False
    return release


@unittest.skipUnless(os.name == "posix", "POSIX shell, git and fcntl required")
class ReleaseQualifier(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="qualifier-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        origin = self.dir / "origin"
        (origin / "scripts").mkdir(parents=True)
        for name in COPIED:
            shutil.copy2(ROOT / "scripts" / name, origin / "scripts" / name)
        (origin / "scripts" / "audit-release-assets.py").write_text(AUDIT_STUB)
        (origin / "tests" / "smoke").mkdir(parents=True)
        (origin / "tests" / "smoke" / "frame_smoke.py").write_text(SMOKE_SHIM)
        (origin / "app").mkdir()
        (origin / "app" / "package.json").write_text(json.dumps({"version": "9.8.7"}))
        git = ["git", "-C", str(origin)]
        subprocess.run(git + ["init", "-q"], check=True)
        subprocess.run(git + ["add", "."], check=True)
        subprocess.run(git + ["-c", "user.name=Release Test", "-c", "user.email=release-test@example.invalid",
                              "commit", "-qm", "fixture"], check=True)
        self.origin = origin
        self.commit = subprocess.check_output(git + ["rev-parse", "HEAD"], text=True).strip()
        self.state = self.dir / "state"
        self.headset = self.dir / "ssh" / "headset"
        (self.headset / "home/.local/share/Steam/logs").mkdir(parents=True)
        self.set_headset(STANDBY, SIGNED_IN)
        self.releases = [published(), draft(), draft(name="Frame Control 9.8.5", rid=40)]
        self.gates = {}
        self.audit = None
        self.hosts = {"frame": "headset"}
        self.extra_env = {}

    def set_headset(self, preflight, steam_log):
        (self.headset / "preflight.json").write_text(json.dumps(preflight))
        (self.headset / "home/.local/share/Steam/logs/connection_log.txt").write_text(steam_log)

    @property
    def lock(self):
        return self.headset / "frame-test.lock"

    def environment(self):
        candidate = next(r for r in self.releases if r["name"] == "Frame Control 9.8.7")
        report = self.audit or asset_audit(candidate)
        if not candidate["draft"]:
            report = dict(report, draftAtAudit=False, updateManifest={"name": "update.json"})
        (self.dir / "audit.json").write_text(json.dumps(report))
        (self.dir / "releases.json").write_text(json.dumps(self.releases))
        (self.dir / "gates.json").write_text(json.dumps({"tag_commit": self.commit, **self.gates}))
        path = os.pathsep.join([str(ROOT / "tests" / "fakegh"), str(ROOT / "tests" / "fakessh"),
                                os.environ["PATH"]])
        return dict(os.environ, PATH=path,
                    FAKEGH_RELEASES=str(self.dir / "releases.json"), FAKEGH_TAGS="v9.8.6 v9.8.7",
                    FAKEGH_LOG=str(self.dir / "gh.log"), FAKEGH_UPLOAD=str(self.dir / "upload.json"),
                    FAKEGH_GATES=str(self.dir / "gates.json"),
                    FAKEGH_STATUSES=str(self.dir / "statuses.json"),
                    FAKESSH_DIR=str(self.dir / "ssh"), FAKESSH_LOG=str(self.dir / "ssh.log"),
                    FAKESSH_HOSTS=json.dumps(self.hosts),
                    FAKE_AUDIT_REPORT=str(self.dir / "audit.json"),
                    QUALIFIER_REAL_SMOKE=str(ROOT / "tests" / "smoke"), **self.extra_env)

    def command(self, *args):
        return [sys.executable, str(QUALIFIER), "--state-dir", str(self.state),
                "--repo-url", str(self.origin), *args]

    def qualify(self, *args):
        result = subprocess.run(self.command(*args), env=self.environment(), capture_output=True,
                                text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def statuses(self):
        path = self.dir / "statuses.json"
        return json.loads(path.read_text()) if path.exists() else []

    def calls(self, name):
        path = self.dir / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def assert_one_status(self, state, text):
        statuses = self.statuses()
        self.assertEqual(len(statuses), 1, statuses)
        status = statuses[0]
        self.assertEqual((status["sha"], status["context"], status["state"]),
                         (self.commit, "frame-control/release-qualified", state), status)
        self.assertIn(text, status["description"])
        self.assertLessEqual(len(status["description"]), 140)
        return status

    def assert_no_release_change(self):
        for call in self.calls("gh.log"):
            if "-X" in call:
                method, endpoint = call[call.index("-X") + 1], call[call.index("-X") + 2]
                self.assertTrue(method == "POST" and ("/statuses/" in endpoint or endpoint.endswith("/dispatches")),
                                call)
            self.assertNotEqual(call[:1], ["release"], call)

    def smoke_started(self):
        return (self.headset / "smoke-started").exists()

    # --- success and idempotence

    def test_success_posts_qualified_status_with_an_accepted_smoke_result(self):
        result = self.qualify()
        status = self.assert_one_status("success", "headset smoke 13/13")
        self.assertEqual(status["description"],
                         f"qualified release 42 SHA256SUMS {self.sums()} (headset smoke 13/13)")
        self.assertFalse(self.lock.exists())
        saved = self.state / "runs" / self.commit / "smoke-result.json"
        check = subprocess.run([sys.executable, str(ROOT / "scripts" / "verify-frame-smoke-result.py"),
                                str(saved), self.commit], capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIs(json.loads(saved.read_text())["lock_released"], True)
        self.assertIn("dry run: would PATCH release 42", result.stdout)
        self.assert_no_release_change()

    def test_second_run_on_a_qualified_tag_changes_nothing_and_force_spares_the_headset(self):
        self.qualify()
        before_gh, before_ssh = len(self.calls("gh.log")), len(self.calls("ssh.log"))
        (self.headset / "smoke-started").unlink()
        result = self.qualify()
        self.assertEqual(len(self.statuses()), 1)
        self.assertIn("already success", result.stdout)
        self.assertEqual(len(self.calls("ssh.log")), before_ssh)
        self.assertFalse(self.smoke_started())
        later = self.calls("gh.log")[before_gh:]
        self.assertTrue(later)
        self.assertTrue(all("-X" not in call for call in later), later)
        # --force re-runs every step, but the accepted smoke result spares the headset.
        result = self.qualify("--tag", "v9.8.7", "--force")
        self.assertIn("reusing headset smoke result", result.stdout)
        self.assertFalse(self.smoke_started())
        self.assertEqual(len(self.statuses()), 1)   # same state and description: not re-posted

    def sums(self, rid=42):
        release = next(r for r in self.releases if r["id"] == rid)
        return next(a["digest"][7:] for a in release["assets"] if a["name"] == "SHA256SUMS")

    def rebuild_draft(self):
        """New installer bytes on the same draft: new digests, so a new SHA256SUMS."""
        release = next(r for r in self.releases if r["id"] == 42)
        for asset in release["assets"]:
            if asset["name"] != "SHA256SUMS":
                asset["digest"] = "sha256:" + hashlib.sha256(asset["digest"].encode()).hexdigest()
        body = "".join(f"{a['digest'][7:]}  {a['name']}\n" for a in release["assets"] if a["name"] != "SHA256SUMS")
        sums = next(a for a in release["assets"] if a["name"] == "SHA256SUMS")
        sums.update(size=len(body), digest="sha256:" + hashlib.sha256(body.encode()).hexdigest())

    def test_rebuilt_draft_is_qualified_again_with_its_new_sha256sums(self):
        self.qualify()
        first = self.sums()
        self.rebuild_draft()
        result = self.qualify()
        self.assertIn("names other artifacts", result.stdout)
        self.assertIn("reusing headset smoke result", result.stdout)
        statuses = self.statuses()
        self.assertEqual(len(statuses), 2, statuses)
        self.assertEqual(statuses[0]["description"],
                         f"qualified release 42 SHA256SUMS {self.sums()} (headset smoke 13/13)")
        self.assertNotEqual(self.sums(), first)

    def test_publisher_publishes_what_was_qualified_and_refuses_changed_artifacts(self):
        self.qualify()
        runs = self.state / "runs" / self.commit
        env = dict(self.environment(), FRAME_SMOKE_RESULT=str(runs / "smoke-result.json"),
                   RELEASE_ASSET_AUDIT=str(runs / "asset-audit.json"))
        publish = [ "sh", str(self.state / "checkout" / "scripts" / "publish-release.sh"), "v9.8.7"]
        done = subprocess.run(publish, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn(f"qualified: release 42 with SHA256SUMS {self.sums()}", done.stdout)
        self.assertIn("published v9.8.7", done.stdout)

        self.rebuild_draft()
        env = dict(self.environment(), FRAME_SMOKE_RESULT=str(runs / "smoke-result.json"),
                   RELEASE_ASSET_AUDIT=str(self.dir / "audit.json"))
        refused = subprocess.run(publish, env=env, capture_output=True, text=True, timeout=120)
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("re-run scripts/release-qualifier.py", refused.stderr)

    # --- pending: what the headset needs

    def test_unreachable_headset_is_pending_and_repeats_without_a_new_status(self):
        self.hosts = {}
        self.qualify()
        self.assert_one_status("pending", "headset unreachable over SSH (frame)")
        self.qualify()
        self.assertEqual(len(self.statuses()), 1)
        self.assertFalse(self.smoke_started())
        self.assertFalse(self.lock.exists())

    def test_unreadable_steam_log_is_pending_but_not_signed_out(self):
        (self.headset / "home/.local/share/Steam/logs/connection_log.txt").unlink()
        self.qualify()
        self.assert_one_status("pending", "could not read the headset's Steam connection log")
        self.assertFalse(self.smoke_started())

    def test_signed_out_steam_is_pending_before_any_smoke(self):
        self.set_headset(STANDBY, SIGNED_OUT)
        self.qualify()
        status = self.assert_one_status("pending", "Steam signed out on headset")
        self.assertNotIn("42", status["description"])
        self.assertFalse(self.smoke_started())
        self.assertFalse(any("frame-test.lock" in " ".join(call) for call in self.calls("ssh.log")))

    def test_steam_signing_out_during_the_smoke_is_pending_not_failure(self):
        self.extra_env = {"FAKE_SMOKE": "steam-signed-out"}
        self.qualify()
        self.assert_one_status("pending", "Steam signed out on headset")
        self.assertTrue(self.smoke_started())
        self.assertFalse(self.lock.exists())

    def test_low_battery_is_pending_with_the_level_and_releases_the_lock(self):
        self.set_headset({"activity": 3, "proximity": [2.0], "battery": [14]}, SIGNED_IN)
        self.qualify()
        self.assert_one_status("pending", "headset battery 14%; smoke needs 20%")
        self.assertFalse(self.smoke_started())
        self.assertFalse(self.lock.exists())

    def test_worn_or_awake_headset_is_pending(self):
        for state, text in (({"activity": 3, "proximity": [180.0], "battery": [90]}, "proximity sensor active"),
                            ({"activity": 1, "proximity": [2.0], "battery": [90]}, "headset awake or in use")):
            with self.subTest(text=text):
                self.set_headset(state, SIGNED_IN)
                shutil.rmtree(self.state, ignore_errors=True)
                (self.dir / "statuses.json").unlink(missing_ok=True)
                self.qualify()
                self.assert_one_status("pending", text)
                self.assertFalse(self.lock.exists())

    def test_busy_headset_lock_is_pending_and_left_to_its_owner(self):
        self.lock.mkdir()
        (self.lock / "owner").write_text("frame-smoke-someone-else")
        self.qualify()
        self.assert_one_status("pending", "headset busy: /tmp/frame-test.lock is held by frame-smoke-someone-else")
        self.assertEqual((self.lock / "owner").read_text(), "frame-smoke-someone-else")
        self.assertFalse(self.smoke_started())

    def test_running_ci_is_pending_without_touching_the_headset(self):
        self.gates = {"release_status": "in_progress", "release_conclusion": None}
        self.qualify()
        self.assert_one_status("pending", "waiting for CI: release.yml run 502 is in_progress")
        self.assertEqual(self.calls("ssh.log"), [])

    def test_missing_path_filtered_run_is_dispatched_once_on_the_release_commit(self):
        self.gates = {"signed_missing": True}
        self.qualify()
        self.assert_one_status("pending", "dispatched 1 path-filtered workflow(s) on main")
        self.qualify()
        dispatches = [call for call in self.calls("gh.log") if call[-1:] == ["ref=main"]]
        self.assertEqual(len(dispatches), 1, dispatches)
        self.assertEqual(dispatches[0][3],
                         "repos/saphid/frame-control/actions/workflows/syncthing-flatpak-package.yml/dispatches")
        self.assertEqual(self.statuses()[0]["description"],
                         "waiting for 1 dispatched workflow(s) at " + self.commit[:12])
        self.assertEqual(self.calls("ssh.log"), [])

    def test_every_missing_path_filtered_run_is_dispatched_in_one_run(self):
        self.gates = {"ownership_missing": True, "signed_missing": True,
                      "sample_runtime_missing": True, "sample_browser_missing": True}
        self.qualify()
        self.assert_one_status("pending", "dispatched 4 path-filtered workflow(s) on main")
        dispatched = sorted(call[3].split("/")[-2] for call in self.calls("gh.log") if call[-1:] == ["ref=main"])
        self.assertEqual(dispatched, ["framey-sample-browser.yml", "framey-sample-runtime.yml",
                                      "syncthing-candidate.yml", "syncthing-flatpak-package.yml"])

    def test_github_errors_in_later_steps_post_nothing_and_the_next_run_qualifies(self):
        # The third checks.yml read is the publisher dry run's own gate check.
        self.extra_env = {"FAKEGH_FAIL_ONCE": "actions/workflows/checks.yml", "FAKEGH_FAIL_AT": "3"}
        failed = subprocess.run(self.command(), env=self.environment(), capture_output=True, text=True, timeout=120)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("publisher dry run: retrying next run (1/8)", failed.stdout)
        self.assertEqual(self.statuses(), [])
        self.qualify()
        self.assert_one_status("success", "headset smoke 13/13")
        self.assertFalse((self.state / "runs" / self.commit / "transient.json").exists())

    def test_audit_download_errors_retry_then_fail_after_eight_runs(self):
        self.extra_env = {"FAKE_AUDIT": "download-502"}
        for run in range(7):
            failed = subprocess.run(self.command(), env=self.environment(), capture_output=True,
                                    text=True, timeout=120)
            self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
            self.assertIn(f"retrying next run ({run + 1}/8)", failed.stdout)
        self.assertEqual(self.statuses(), [])
        self.qualify()
        self.assert_one_status("failure", "installer audit: failed 8 runs in a row")

    def run_failing(self):
        result = subprocess.run(self.command(), env=self.environment(), capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        return result.stdout

    def test_persistent_gh_read_error_outside_the_gates_surfaces_after_eight_runs(self):
        self.gates = {"signed_missing": True}
        self.extra_env = {"FAKEGH_FAIL_ALL": "git/ref/heads/main"}
        for run in range(7):
            self.assertIn(f"GitHub: retrying next run ({run + 1}/8)", self.run_failing())
        self.assertEqual(self.statuses(), [])
        self.qualify()
        self.assert_one_status("failure", "GitHub: failed 8 runs in a row")

    def test_each_step_counts_its_own_github_errors(self):
        # A 7-run outage in the CI gate reads, then one error in the dry run's read.
        self.extra_env = {"FAKEGH_FAIL_ALL": "actions/workflows/checks.yml"}
        for run in range(7):
            self.assertIn(f"CI gates: retrying next run ({run + 1}/8)", self.run_failing())
        self.extra_env = {"FAKEGH_FAIL_ONCE": "actions/workflows/checks.yml", "FAKEGH_FAIL_AT": "3"}
        self.assertIn("publisher dry run: retrying next run (1/8)", self.run_failing())
        self.assertEqual(self.statuses(), [])
        self.qualify()
        self.assert_one_status("success", "headset smoke 13/13")

    def test_inconsistent_run_list_while_dispatching_is_a_failure_not_a_crash(self):
        self.gates = {"signed_missing": True, "incomplete_workflow": "framey-sample-browser.yml"}
        result = self.qualify()
        self.assertNotIn("Traceback", result.stdout + result.stderr)
        self.assert_one_status("failure", "CI gate failed: incomplete or duplicate framey-sample-browser.yml")

    def test_transient_github_error_posts_nothing_and_the_next_run_qualifies(self):
        self.extra_env = {"FAKEGH_FAIL_ONCE": "actions/workflows/checks.yml"}
        failed = subprocess.run(self.command(), env=self.environment(), capture_output=True, text=True, timeout=120)
        self.assertEqual(failed.returncode, 1, failed.stdout + failed.stderr)
        self.assertIn("retrying next run", failed.stdout)
        self.assertEqual(self.statuses(), [])
        self.qualify()
        self.assert_one_status("success", "headset smoke 13/13")

    # --- failure

    def test_failed_gate_is_failure_without_touching_the_headset(self):
        self.gates = {"bad_job": "e2e", "bad_job_conclusion": "failure"}
        self.qualify()
        self.assert_one_status("failure", "CI gate failed: run 501 attempt 1 has unfinished, failed")
        self.assertEqual(self.calls("ssh.log"), [])
        self.qualify()
        self.assertEqual(len(self.statuses()), 1)

    def test_path_filtered_run_missing_after_main_moved_is_failure(self):
        self.gates = {"ownership_missing": True, "main_head": "c" * 40}
        self.qualify()
        self.assert_one_status("failure", "syncthing-candidate.yml never ran at the release commit")
        self.assertFalse(any(call[-1:] == ["ref=main"] for call in self.calls("gh.log")))

    def test_failed_audit_is_failure_before_the_headset(self):
        self.extra_env = {"FAKE_AUDIT": "fail"}
        self.qualify()
        self.assert_one_status("failure", "installer audit failed: asset audit failed")
        self.assertFalse(self.smoke_started())

    def test_failed_smoke_step_is_failure_and_releases_the_lock(self):
        self.extra_env = {"FAKE_SMOKE": "fail"}
        self.qualify()
        self.assert_one_status("failure", "headset smoke failed: x86_64: install")
        self.assertFalse(self.lock.exists())
        self.assertFalse((self.state / "runs" / self.commit / "smoke-result.json").exists())

    def test_stop_signal_mid_smoke_releases_the_lock_and_posts_nothing(self):
        self.extra_env = {"FAKE_SMOKE": "hang"}
        child = subprocess.Popen(self.command(), env=self.environment(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        deadline = time.monotonic() + 60
        while not self.smoke_started() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(self.smoke_started())
        self.assertTrue(self.lock.exists())
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, output)
        self.assertFalse(self.lock.exists(), output)
        self.assertEqual(self.statuses(), [])

    def test_stop_signal_while_the_smoke_takes_its_lock_still_releases_it(self):
        # The lock exists on the headset 3 s before the smoke hears so: a SIGINT in
        # that gap would escape frame_smoke.py before its lock-releasing finally.
        self.extra_env = {"FAKE_SMOKE": "hang", "FAKESSH_LOCK_REPLY_DELAY": "3"}
        child = subprocess.Popen(self.command(), env=self.environment(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        deadline = time.monotonic() + 60
        while not self.lock.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.lock.exists())
        self.assertFalse(self.smoke_started())
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, output)
        self.assertFalse(self.lock.exists(), output)
        self.assertEqual(self.statuses(), [])

    def test_stop_signal_while_a_failed_smoke_releases_its_lock_waits_for_the_release(self):
        # run_smoke raises, so no "==> N passed" line precedes the 3 s release.
        self.extra_env = {"FAKE_SMOKE": "error", "FAKESSH_RELEASE_CONNECT_DELAY": "3"}
        child = subprocess.Popen(self.command(), env=self.environment(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        deadline = time.monotonic() + 60
        while not self.smoke_started() and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.8)   # the release ssh is now connecting
        self.assertTrue(self.lock.exists())
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, output)
        self.assertFalse(self.lock.exists(), output)
        self.assertEqual(self.statuses(), [])

    def test_lock_left_by_the_smoke_is_released_with_its_own_token(self):
        self.extra_env = {"FAKE_SMOKE": "strand"}   # its lock mkdir answers at once
        result = self.qualify()
        self.assertIn("the smoke left its own headset lock", result.stdout)
        self.assertFalse(self.lock.exists())
        self.assert_one_status("success", "headset smoke 13/13")

    def test_lock_the_smoke_could_not_release_is_released_and_retried(self):
        self.extra_env = {"FAKE_SMOKE": "release-fails"}
        out = self.run_failing()
        self.assertIn("headset smoke lock: retrying next run (1/8)", out)
        self.assertIn("the qualifier released it", out)
        self.assertFalse(self.lock.exists())
        self.assertEqual(self.statuses(), [])
        self.extra_env = {}
        self.qualify()
        self.assert_one_status("success", "headset smoke 13/13")

    def start_qualifier(self, *args):
        child = subprocess.Popen(self.command(*args), env=self.environment(), stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: child.poll() is None and child.kill())
        return child

    def test_stop_signal_while_the_qualifier_releases_a_left_lock_waits_for_it(self):
        self.extra_env = {"FAKE_SMOKE": "strand", "FAKESSH_RELEASE_CONNECT_DELAY": "3"}
        child = self.start_qualifier()
        seen = []
        for line in child.stdout:
            seen.append(line)
            if "the smoke left its own headset lock" in line:
                child.send_signal(signal.SIGTERM)
                break
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, "".join(seen) + output)
        self.assertFalse(self.lock.exists(), output)
        self.assertEqual(self.statuses(), [])

    def test_signal_handler_does_no_io(self):
        # A print interrupted by the handler and repeated inside it raises
        # "reentrant call" and could abort a lock release.
        qualifier_module = runpy.run_path(str(QUALIFIER), run_name="release_qualifier")
        q = qualifier_module["Qualifier"](qualifier_module["parse_args"](["--state-dir", str(self.state)]))

        class NoWrites:
            def write(self, _text):
                raise AssertionError("the signal handler wrote output")
            flush = write

        for busy in ("recovering", "child"):
            with self.subTest(busy=busy), mock.patch.object(sys, "stdout", NoWrites()):
                q.stopping, q.recovering, q.child = 0, busy == "recovering", object() if busy == "child" else None
                q.on_signal(signal.SIGTERM, None)
                self.assertEqual(q.stopping, signal.SIGTERM)

    def test_smoke_killed_after_the_grace_still_has_its_lock_released(self):
        self.extra_env = {"FAKE_SMOKE": "deaf"}
        self.qualify("--smoke-timeout", "1", "--smoke-stop-grace", "1")
        self.assert_one_status("failure", "headset smoke did not stop and was killed; the qualifier released its lock")
        self.assertFalse(self.lock.exists())

    def test_stop_signal_posts_nothing_even_when_the_lock_cannot_be_released(self):
        self.extra_env = {"FAKE_SMOKE": "stuck-hang"}
        self.addCleanup(lambda: self.lock.exists() and self.lock.chmod(0o755))
        child = self.start_qualifier()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and not (
                self.lock.exists() and self.lock.stat().st_mode & 0o777 == 0o555):
            time.sleep(0.05)
        child.send_signal(signal.SIGTERM)
        output, _ = child.communicate(timeout=60)
        self.assertEqual(child.returncode, 130, output)
        self.assertIn("is still held and could not be released", output)
        self.assertEqual(self.statuses(), [])

    def test_lock_left_by_another_owner_is_never_touched(self):
        # The smoke cannot take a busy lock, so its token never owns it.
        self.lock.mkdir()
        (self.lock / "owner").write_text("frame-smoke-0123456789abcdef0123")
        self.qualify()
        self.assertEqual((self.lock / "owner").read_text(), "frame-smoke-0123456789abcdef0123")

    def test_smoke_timeout_while_it_takes_its_lock_still_releases_it(self):
        self.extra_env = {"FAKE_SMOKE": "hang", "FAKESSH_LOCK_REPLY_DELAY": "3"}
        self.qualify("--smoke-timeout", "0.5")
        self.assert_one_status("failure", "headset smoke timed out")
        self.assertFalse(self.lock.exists())

    def test_smoke_timeout_is_failure_and_releases_the_lock(self):
        self.extra_env = {"FAKE_SMOKE": "hang"}
        self.qualify("--smoke-timeout", "2")
        self.assert_one_status("failure", "headset smoke timed out")
        self.assertFalse(self.lock.exists())

    # --- which release

    def test_published_release_qualifies_through_the_publishers_refusal(self):
        manifest = {"id": 300, "name": "update.json", "size": 10, "digest": "sha256:" + "e" * 64}
        candidate = published("v9.8.7", rid=42)
        candidate["assets"].append(manifest)
        self.releases = [published(), candidate]
        result = self.qualify("--tag", "v9.8.7")
        self.assert_one_status("success", f"qualified release 42 SHA256SUMS {self.sums()} (published; smoke 13/13)")
        self.assertIn("is already published", result.stdout)
        self.assert_no_release_change()

    def test_no_draft_newer_than_the_latest_release_is_a_no_op(self):
        withdrawn = draft(name="Frame Control 9.9.0", rid=50)
        withdrawn["body"] = "> **WITHDRAWN** broken"
        self.releases = [published("v9.8.7", rid=42), draft(name="Frame Control 9.8.6", rid=43), withdrawn]
        result = self.qualify()
        self.assertIn("nothing to qualify", result.stdout)
        self.assertEqual(self.statuses(), [])
        self.assertEqual(self.calls("ssh.log"), [])
        self.assertTrue(all("statuses" not in " ".join(call) for call in self.calls("gh.log")))


if __name__ == "__main__":
    unittest.main()
