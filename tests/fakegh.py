"""Fake `gh` and `t3` for the PR shepherd tests (tests/test_frame_pipeline.py).

    python fakegh.py gh STATE.json <gh args...>
    python fakegh.py t3 LOG.jsonl thread send <thread> -    (message on stdin)

STATE.json holds the fake GitHub: {"prs": {num: raw PR}, "checks": {sha: [check runs]},
"statuses": {sha: [statuses]}, "main_sha": str, "compare": [commits], "release_runs": [workflow runs],
"issues": [issues], "calls": [argv...]}. "fail_all": true fails every call; "fail_compare": N fails the
next N compare calls.
"""
import json
import sys
from pathlib import Path


def gh(state_path: Path, args: list) -> int:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state.setdefault("calls", []).append(args)
    out = None
    code = 0
    if state.get("fail_all"):
        code, out = 1, "HTTP 502: Bad Gateway"
    elif args[:1] == ["api"] and "-X" in args:
        path = args[3]
        sha = path.rsplit("/", 1)[-1]
        fields = dict(a.split("=", 1) for a in args[4:] if "=" in a)
        sts = [s for s in state.setdefault("statuses", {}).get(sha, []) if s["context"] != fields["context"]]
        state["statuses"][sha] = [{"context": fields["context"], "state": fields["state"], "description": fields.get("description", "")}] + sts
        out = {"id": 1}
    elif args[:1] == ["api"]:
        path = args[1]
        repo_path = path.split("?", 1)[0]
        parts = repo_path.split("/")
        if parts[3] == "pulls" and len(parts) == 4:
            page = int(path.rsplit("page=", 1)[-1]) if "page=" in path else 1
            out = [p for p in state["prs"].values() if p["state"] == "open"] if page == 1 else []
        elif parts[3] == "pulls":
            out = state["prs"][parts[4]]
        elif parts[3] == "commits" and parts[5] == "check-runs":
            page = int(path.rsplit("page=", 1)[-1]) if "page=" in path else 1
            out = {"check_runs": state.get("checks", {}).get(parts[4], []) if page == 1 else []}
        elif parts[3] == "commits" and parts[5] == "status":
            out = {"statuses": state.get("statuses", {}).get(parts[4], [])}
        elif parts[3] == "branches":
            out = {"commit": {"sha": state["main_sha"]}}
        elif parts[3] == "compare":
            if state.get("fail_compare", 0) > 0:
                state["fail_compare"] -= 1
                code, out = 1, "HTTP 502: Bad Gateway"
            else:
                out = {"commits": state.get("compare", [])}
        elif parts[3] == "actions":
            out = {"workflow_runs": state.get("release_runs", [])}
        elif parts[3] == "issues":
            out = state.get("issues", [])
        else:
            code, out = 1, f"fakegh: no route for {path}"
    elif args[:2] == ["pr", "merge"]:
        num = args[2]
        pr = state["prs"][num]
        want = args[args.index("--match-head-commit") + 1]
        if pr["head"]["sha"] != want:
            code, out = 1, "GraphQL: Head branch was modified. Review and try the merge again."
        else:
            pr["state"], pr["merged"] = "closed", True
            pr["merge_commit_sha"] = "m" * 40
            state.setdefault("merged", []).append(int(num))
            out = ""
    else:
        code, out = 1, f"fakegh: unsupported {args}"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if code:
        sys.stderr.write(str(out))
    elif out != "":
        sys.stdout.write(json.dumps(out))
    return code


def t3(log_path: Path, args: list) -> int:
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"args": args, "message": sys.stdin.read()}) + "\n")
    return 0


if __name__ == "__main__":
    kind, path = sys.argv[1], Path(sys.argv[2])
    sys.exit(gh(path, sys.argv[3:]) if kind == "gh" else t3(path, sys.argv[3:]))
