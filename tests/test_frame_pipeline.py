"""PR shepherd controller (automation/frame_pipeline.py) decisions, driven through a fake gh and t3."""
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "automation"))
import frame_pipeline as fp  # noqa: E402

FAKE = str(Path(__file__).resolve().parent / "fakegh.py")
REPO = "saphid/frame-control"
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


def raw_pr(num, sha, author="saphid", labels=(), draft=False, mergeable=True, head_repo=REPO):
    return {"number": num, "title": f"PR {num}", "html_url": f"https://github.com/{REPO}/pull/{num}",
            "state": "open", "merged": False, "draft": draft, "user": {"login": author},
            "head": {"ref": f"feat/{num}", "sha": sha, "repo": {"full_name": head_repo}},
            "base": {"ref": "main"}, "labels": [{"name": n} for n in labels],
            "mergeable": mergeable, "mergeable_state": "clean" if mergeable else "dirty", "merge_commit_sha": None}


def run(name, status="completed", conclusion="success"):
    return {"name": name, "status": status, "conclusion": conclusion if status == "completed" else None}


GREEN = [run("checks"), run("e2e"), run("draft", conclusion="skipped")]
FAILED = [run("checks", conclusion="failure"), run("e2e")]
PENDING = [run("checks", status="in_progress"), run("e2e")]


class ShepherdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "gh.json"
        self.t3log = self.tmp / "t3.jsonl"
        self.gh_state = {"prs": {}, "checks": {}, "statuses": {}, "main_sha": "f" * 40, "compare": []}
        self.save()
        prompts = self.tmp / "prompts"
        prompts.mkdir()
        for kind in ("repair", "verify"):
            (prompts / f"{kind}.md").write_text(f"{kind} #{{pr_number}} @ {{head_sha}} attempt {{attempt}}", encoding="utf-8")
        cfg = fp.load_config(None)
        cfg.update({"state_dir": str(self.tmp / "state"), "prompts_dir": str(prompts),
                    "gh_cmd": [sys.executable, FAKE, "gh", str(self.state)],
                    "t3_cmd": [sys.executable, FAKE, "t3", str(self.t3log)], "controller_path": "/x/frame_pipeline.py"})
        cfg["limits"] = {**cfg["limits"], "repair_grace_minutes": 0}
        self.sh = fp.Shepherd(cfg)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def save(self):
        self.state.write_text(json.dumps(self.gh_state), encoding="utf-8")

    def load(self):
        self.gh_state = json.loads(self.state.read_text(encoding="utf-8"))
        return self.gh_state

    def add_pr(self, num, sha, checks, verified=False, **kw):
        self.load()
        self.gh_state["prs"][str(num)] = raw_pr(num, sha, **kw)
        self.gh_state["checks"][sha] = checks
        if verified:
            self.gh_state["statuses"][sha] = [{"context": "frame-control/verified", "state": "success"}]
        self.save()

    def messages(self):
        if not self.t3log.exists():
            return []
        return [json.loads(line)["message"] for line in self.t3log.read_text(encoding="utf-8").splitlines()]

    def merge_calls(self):
        return [c for c in self.load().get("calls", []) if c[:2] == ["pr", "merge"]]

    def tick(self, key=""):
        return self.sh.tick(replay_key=key)

    def decision(self, plan, num):
        return plan["decisions"][str(num)]["decision"]

    # ---- the cases the brief names ----
    def test_pending_checks_do_nothing(self):
        self.add_pr(901, SHA_A, PENDING)
        plan = self.tick()
        self.assertEqual(self.decision(plan, 901), "pending")
        self.assertEqual(plan["actions"], [])
        self.assertEqual(self.messages(), [])

    def test_missing_required_check_is_pending_not_green(self):
        self.add_pr(901, SHA_A, [run("e2e")], verified=True)
        self.assertEqual(self.decision(self.tick(), 901), "pending")

    def test_failed_checks_start_exactly_one_repair(self):
        self.add_pr(902, SHA_A, FAILED)
        plan = self.tick()
        self.assertEqual(self.decision(plan, 902), "repair")
        self.assertEqual([a["action"] for a in plan["actions"]], ["dispatch_repair"])
        act = plan["actions"][0]
        self.assertEqual((act["model"], act["provider"], act["head_sha"]), ("claude-opus-5-5", "claudeAgent", SHA_A))
        self.assertIn("ci_failed: checks", act["reason"])
        self.assertEqual(Path(act["prompt_path"]).read_text(encoding="utf-8"), f"repair #902 @ {SHA_A} attempt 1")
        self.sh.record_dispatch(act["run_id"], "wf-1")
        plan2 = self.tick()
        self.assertEqual(self.decision(plan2, 902), "run_active")
        self.assertEqual(plan2["actions"], [])

    def test_grace_period_before_repair(self):
        self.sh.cfg["limits"]["repair_grace_minutes"] = 20
        self.add_pr(902, SHA_A, FAILED)
        plan = self.tick()
        self.assertEqual(self.decision(plan, 902), "failed_grace")
        self.assertEqual(plan["actions"], [])

    def test_merge_conflict_starts_repair(self):
        self.add_pr(903, SHA_A, PENDING, mergeable=False)
        plan = self.tick()
        self.assertEqual(self.decision(plan, 903), "repair")
        self.assertEqual(plan["actions"][0]["reason"], "merge_conflict")

    def test_three_failed_repairs_stop_and_ask_once(self):
        self.add_pr(904, SHA_A, FAILED)
        for attempt in range(3):
            plan = self.tick()
            self.assertEqual(self.decision(plan, 904), "repair", attempt)
            self.sh.complete_run(plan["actions"][0]["run_id"], "failed", "FAILED", "could not reproduce")
        plan = self.tick()
        self.assertEqual(self.decision(plan, 904), "stop_ask")
        self.assertEqual(plan["actions"], [])
        plan = self.tick()
        self.assertEqual(self.decision(plan, 904), "stopped")
        asks = [m for m in self.messages() if "needs a person" in m]
        self.assertEqual(len(asks), 1)
        self.assertIn("#904", asks[0])
        self.assertFalse(self.sh.status()["paused"])  # one PR's strikes stop that PR, not everything

    def test_provider_failure_does_not_spend_an_attempt(self):
        self.add_pr(904, SHA_A, FAILED)
        plan = self.tick()
        self.sh.complete_run(plan["actions"][0]["run_id"], "failed", reason="429 rate limit", provider_failure=True)
        self.assertEqual(self.sh.status()["prs"][0]["repairs"], 0)

    def test_quota_holds_the_lane(self):
        self.add_pr(904, SHA_A, FAILED)
        out = self.sh.record_provider_error("", "Claude usage limit reached; resets in 2h")
        self.assertEqual(out["class"], "quota")
        plan = self.tick()
        self.assertEqual(self.decision(plan, 904), "lane_held")
        self.assertEqual(plan["actions"], [])
        self.sh.record_provider_success()
        self.assertEqual(self.decision(self.tick(), 904), "repair")

    def test_ready_notifies_once_per_batch(self):
        self.add_pr(905, SHA_A, GREEN, verified=True)
        plan = self.tick()
        self.assertEqual(self.decision(plan, 905), "ready")
        self.assertEqual(plan["notified"], [905])
        self.tick()
        self.tick()
        self.assertEqual(len(self.messages()), 1)
        self.assertIn("Ready to land: #905 (aaaaaaaaaaaa)", self.messages()[0])
        self.assertIn(f"land --pr 905 --head {SHA_A}", self.messages()[0])
        self.add_pr(906, SHA_B, GREEN, verified=True)
        self.tick()
        self.assertEqual(len(self.messages()), 2)
        self.assertIn("#905", self.messages()[1])
        self.assertIn("#906", self.messages()[1])
        self.assertEqual(self.merge_calls(), [])  # ask-to-land: never merges by itself

    def test_failed_send_is_retried_next_tick(self):
        self.add_pr(905, SHA_A, GREEN, verified=True)
        self.sh.cfg["t3_cmd"] = [sys.executable, "-c", "import sys; sys.exit(3)"]
        self.assertEqual(self.tick()["notified"], [])
        self.sh.cfg["t3_cmd"] = [sys.executable, FAKE, "t3", str(self.t3log)]
        self.assertEqual(self.tick()["notified"], [905])
        self.assertEqual(len(self.messages()), 1)

    def test_green_without_verdict_waits(self):
        self.add_pr(907, SHA_A, GREEN)
        plan = self.tick()
        self.assertEqual(self.decision(plan, 907), "awaiting_verdict")
        self.assertEqual(self.messages(), [])

    def test_hold_label_keeps_automation_away(self):
        self.add_pr(908, SHA_A, FAILED, labels=["hold"])
        self.add_pr(909, SHA_B, GREEN, verified=True, labels=["hold"])
        plan = self.tick()
        self.assertEqual((self.decision(plan, 908), self.decision(plan, 909)), ("held", "held"))
        self.assertEqual(plan["actions"], [])
        self.assertEqual(self.messages(), [])
        self.assertTrue(self.sh.guard(908, SHA_A)["held"])
        with self.assertRaises(fp.Refused):
            self.sh.land(909, SHA_B)
        self.assertEqual(self.merge_calls(), [])

    def test_pause_stops_repairs_notices_and_landing_until_resumed(self):
        self.add_pr(910, SHA_A, FAILED)
        self.add_pr(911, SHA_B, GREEN, verified=True)
        self.sh.manual_pause("testing")
        plan = self.tick()
        self.assertTrue(plan["paused"])
        self.assertEqual((self.decision(plan, 910), self.decision(plan, 911)), ("paused", "paused"))
        self.assertEqual(plan["actions"], [])
        self.assertFalse(any("Ready to land" in m for m in self.messages()))
        with self.assertRaises(fp.Refused):
            self.sh.land(911, SHA_B)
        self.assertTrue(self.tick()["paused"])  # stays paused
        self.sh.resume()
        plan = self.tick()
        self.assertEqual((self.decision(plan, 910), self.decision(plan, 911)), ("repair", "ready"))

    def test_land_refuses_if_head_moved(self):
        self.add_pr(912, SHA_A, GREEN, verified=True)
        self.tick()
        self.add_pr(912, SHA_B, GREEN, verified=True)  # a new push after the ready notice
        with self.assertRaises(fp.Refused) as cm:
            self.sh.land(912, SHA_A)
        self.assertIn("head_moved", str(cm.exception))
        self.assertEqual(self.merge_calls(), [])

    def test_land_merges_exact_head_and_refuses_without_verdict(self):
        self.add_pr(913, SHA_A, GREEN)
        with self.assertRaises(fp.Refused):
            self.sh.land(913, SHA_A)
        self.add_pr(913, SHA_A, GREEN, verified=True)
        out = self.sh.land(913, SHA_A)
        self.assertTrue(out["merged"])
        self.assertEqual(self.merge_calls(), [["pr", "merge", "913", "-R", REPO, "--merge", "--match-head-commit", SHA_A]])

    def test_land_refuses_cancelled_attempt(self):
        self.add_pr(914, SHA_A, GREEN + [run("android", conclusion="cancelled")], verified=True)
        with self.assertRaises(fp.Refused):
            self.sh.land(914, SHA_A)
        self.assertEqual(self.decision(self.tick(), 914), "repair")

    def test_outside_contributor_prs_are_untouched(self):
        self.add_pr(676, SHA_A, FAILED, author="someone-else")
        self.add_pr(915, SHA_B, FAILED, head_repo="someone-else/frame-control")
        plan = self.tick()
        self.assertEqual(plan["decisions"], {})
        self.assertEqual(plan["actions"], [])
        with self.assertRaises(fp.Refused):
            self.sh.land(676, SHA_A)

    def test_draft_prs_wait(self):
        self.add_pr(916, SHA_A, FAILED, draft=True)
        plan = self.tick()
        self.assertEqual(self.decision(plan, 916), "draft")
        self.assertEqual(plan["actions"], [])

    def test_replay_key_returns_the_same_plan(self):
        self.add_pr(917, SHA_A, FAILED)
        first = self.tick("2026-12-11T04:00:00Z")
        again = self.tick("2026-12-11T04:00:00Z")
        self.assertTrue(again["replayed"])
        self.assertEqual(first["actions"][0]["run_id"], again["actions"][0]["run_id"])
        self.assertEqual(len(self.sh.status()["live_runs"]), 1)

    def test_concurrency_limit(self):
        self.sh.cfg["limits"]["max_concurrent_runs"] = 1
        self.add_pr(918, SHA_A, FAILED)
        self.add_pr(919, SHA_B, FAILED)
        plan = self.tick()
        self.assertEqual(sorted(d["decision"] for d in plan["decisions"].values()), ["queued", "repair"])

    # ---- verdicts and re-verify ----
    def verdict(self, head, verdict="APPROVED", **kw):
        return {"headSha": head, "verdict": verdict, "rounds": 3, "models": ["claude-opus-5-5"], "openFindings": 0,
                "summary": "ok", **kw}

    def test_record_verdict_posts_status_on_exact_head(self):
        self.add_pr(920, SHA_A, GREEN)
        out = self.sh.record_verdict(920, self.verdict(SHA_A))
        self.assertTrue(out["ok"])
        self.assertEqual(self.load()["statuses"][SHA_A][0]["context"], "frame-control/verified")
        self.assertEqual(self.decision(self.tick(), 920), "ready")
        for bad in (self.verdict(SHA_B), self.verdict(SHA_A, models=["gpt-6.2-sol"]),
                    self.verdict(SHA_A, openFindings=1), self.verdict("abc")):
            with self.assertRaises(fp.Refused):
                self.sh.record_verdict(920, bad)

    def test_repair_push_then_reverify_then_ready(self):
        self.add_pr(921, SHA_A, GREEN)
        self.sh.record_verdict(921, self.verdict(SHA_A))
        self.add_pr(921, SHA_B, FAILED)  # the worker pushed again and CI failed
        plan = self.tick()
        self.sh.complete_run(plan["actions"][0]["run_id"], "completed", "PUSHED", "fixed; checks pending on new head", SHA_C)
        self.add_pr(921, SHA_C, PENDING)
        self.assertEqual(self.decision(self.tick(), 921), "pending")
        self.add_pr(921, SHA_C, GREEN)
        plan = self.tick()
        self.assertEqual(self.decision(plan, 921), "verify")
        act = plan["actions"][0]
        self.assertEqual(act["action"], "dispatch_verify")
        self.assertEqual(Path(act["prompt_path"]).read_text(encoding="utf-8"), f"verify #921 @ {SHA_C} attempt 1")
        self.sh.record_verdict(921, self.verdict(SHA_C, rounds=1), source="shepherd-verify")
        self.sh.complete_run(act["run_id"], "completed", "APPROVED")
        self.assertEqual(self.decision(self.tick(), 921), "ready")

    def test_reverify_rejection_stops_and_asks(self):
        self.add_pr(922, SHA_A, FAILED)
        plan = self.tick()
        self.sh.complete_run(plan["actions"][0]["run_id"], "completed", "PUSHED", "fixed", SHA_C)
        self.add_pr(922, SHA_C, GREEN)
        plan = self.tick()
        self.sh.record_verdict(922, self.verdict(SHA_C, "CHANGES_REQUESTED", openFindings=1))
        self.sh.complete_run(plan["actions"][0]["run_id"], "completed", "CHANGES_REQUESTED")
        self.assertEqual(self.decision(self.tick(), 922), "stop_ask")
        self.tick()
        self.assertEqual(len([m for m in self.messages() if "needs a person" in m]), 1)

    # ---- auto-pause ----
    def test_red_main_after_automated_merge_pauses(self):
        self.add_pr(923, SHA_A, GREEN, verified=True)
        self.sh.land(923, SHA_A)
        self.load()
        self.gh_state["checks"]["m" * 40] = [run("checks", conclusion="failure")]
        self.save()
        plan = self.tick()
        self.assertTrue(plan["paused"])
        self.assertIn("main is red after the automated merge of #923", plan["pause_reason"])
        self.assertEqual(len([m for m in self.messages() if "paused" in m]), 1)

    def test_revert_of_automated_merge_pauses(self):
        self.add_pr(924, SHA_A, GREEN, verified=True)
        self.tick()
        self.sh.land(924, SHA_A)
        self.load()
        self.gh_state["checks"]["m" * 40] = GREEN
        self.gh_state["main_sha"] = "e" * 40
        self.gh_state["compare"] = [{"sha": "e" * 40, "commit": {"message": 'Revert "feat: x (#924)"\n\nThis reverts commit ' + "m" * 40 + "."}}]
        self.save()
        plan = self.tick()
        self.assertTrue(plan["paused"])
        self.assertIn("reverts", plan["pause_reason"])

    def test_repeated_repair_failures_across_prs_pause(self):
        for i, sha in enumerate((SHA_A, SHA_B)):
            self.add_pr(930 + i, sha, FAILED)
        for _ in range(2):
            plan = self.tick()
            for act in plan["actions"]:
                self.sh.complete_run(act["run_id"], "failed", "FAILED", "no")
        self.assertTrue(self.sh.status()["paused"])

    def test_github_outage_blocks_without_crashing(self):
        self.load()
        self.gh_state["fail_all"] = True
        self.save()
        plan = self.tick()
        self.assertEqual(plan["actions"], [])
        self.assertTrue(plan["blocked_reasons"][0].startswith("github:"))

    # ---- guarded push ----
    def test_guarded_push_refuses_if_head_moved_or_held(self):
        self.add_pr(925, SHA_B, FAILED)
        out = self.sh.guarded_push(925, str(self.tmp), "feat/925", SHA_A)
        self.assertFalse(out["pushed"])
        self.assertIn("head_moved", out["refused"])
        self.assertFalse(self.sh.guarded_push(925, str(self.tmp), "main", SHA_B)["pushed"])
        self.assertFalse(self.sh.guarded_push(925, str(self.tmp), "feat/925", "abc")["pushed"])
        self.add_pr(925, SHA_B, FAILED, labels=["hold"])
        self.assertIn("hold", self.sh.guarded_push(925, str(self.tmp), "feat/925", SHA_B)["refused"])


class PureLogicTest(unittest.TestCase):
    def test_classify_provider_error(self):
        now = 1_000_000
        self.assertEqual(fp.classify_provider_error("You've hit your usage limit; resets in 3h 5m", now),
                         {"class": "quota", "reset_at": now + 3 * 3600 + 300})
        self.assertEqual(fp.classify_provider_error("429 Too Many Requests", now)["class"], "429")
        self.assertEqual(fp.classify_provider_error("agent turn cut short: failed", now)["class"], "5xx")
        self.assertEqual(fp.classify_provider_error("tests failed", now)["class"], "other")

    def test_summarize_checks_ignores_own_status_and_counts_cancelled(self):
        s = fp.summarize_checks([run("checks"), run("android", conclusion="cancelled")],
                                [{"context": "frame-control/verified", "state": "failure"}], ["checks"], ["frame-control/verified"])
        self.assertEqual((s["state"], s["cancelled"], s["failed"]), ("failed", ["android"], []))


if __name__ == "__main__":
    unittest.main()
