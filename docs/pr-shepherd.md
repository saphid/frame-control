# PR shepherd

The PR shepherd looks after the pull requests that our worker threads open in `saphid/frame-control`. Workers open a PR and stop. Nobody waits on CI. The shepherd reads the checks, starts a short repair run when they fail, and asks the PM to land a PR when it is ready. It never merges by itself.

It follows the design of PR Hunter (Alex's T3 Code workflow): a dispatcher with no model runs every 2 minutes, a deterministic controller reads GitHub and decides, and agent runs start only when something needs doing.

## Parts

| Part | Where |
| --- | --- |
| Controller | `automation/frame_pipeline.py`, installed to `~/.local/share/frame-pr-shepherd/` on lxso2 |
| Workflows | `automation/workflows/frame-pr-shepherd.ts`, installed to `~/.t3/workflows/frame-pr-shepherd.ts` |
| Run briefs | `automation/shepherd-prompts/repair.md` and `verify.md` |
| State | `~/.local/state/frame-control-pipeline/` (`state.sqlite`, `status.md`, `audit.jsonl`). Never in the repo. |
| Tests | `tests/test_frame_pipeline.py`, with the fake `gh` and `t3` in `tests/fakegh.py` |

The workflow file holds four T3 workflows:

- `frame-shepherd-dispatch`: every 2 minutes, one at a time, no model. It runs `frame_pipeline.py tick` and starts the runs the plan names. Each run's key is its run id, so a replayed tick never starts a run twice.
- `frame-shepherd-repair`: one Claude Opus 5.5 thread in a fresh worktree of the Frame Control project. It fixes a failed check or a merge conflict, pushes through the guarded push, and ends with "checks pending on new head".
- `frame-shepherd-verify`: after a repair pushed a new head and its checks are green, a fresh Opus 5.5 thread reviews the repair. Only findings that a run proves count. The controller turns its typed verdict into the `frame-control/verified` status.
- `frame-shepherd-pause-notice`: one Resume / Keep paused question when the shepherd pauses. No answer in 24 hours means it stays paused.

## What a tick decides

Only open PRs authored by `saphid` from a branch in this repo, based on `main`, are in scope. PRs from other people are never read for action, labelled, repaired or merged.

| Decision | When | What happens |
| --- | --- | --- |
| `held` | the PR has the `hold` label | nothing |
| `draft` | draft PR | nothing |
| `run_active` | a repair or verify run is in flight | nothing |
| `pending` | a check is queued or running, the `checks` check has not reported yet, or GitHub is still computing mergeability | nothing |
| `failed_grace` | a check failed or was cancelled, or the PR conflicts with `main`, less than 20 minutes ago | nothing yet; the worker may still be on it |
| `repair` | the failure or conflict outlasted the grace time | one repair run (at most 2 runs at once) |
| `stop_ask` → `stopped` | 3 repair attempts are used up, or the review after a repair did not approve | one "needs a person" message to the PM, then no more repairs |
| `awaiting_verdict` | every check is green, but there is no `frame-control/verified` status on this head | nothing; the worker records its review verdict |
| `verify` | green on a head that a shepherd repair pushed | one re-verify run |
| `changes_requested` | the verdict on this head requests changes | nothing |
| `ready` | every check is green with no cancelled attempt, and `frame-control/verified` is `success` on this exact head | part of the next "Ready to land" message |
| `paused` | automation is paused | nothing |
| `lane_held` | the Opus 5.5 lane hit its quota or rate limit | nothing until the reset time |

"Every check" means every latest check run and commit status on the head commit (the repo has no branch protection, so there is no smaller "required" list). The `checks` workflow must be among them.

## Ready to land (ask-to-land mode)

When new PRs become ready, the shepherd sends one message to the PM thread for the batch:

```text
Ready to land: #956 (842b7665a0b8), #957 (…)
```

It lists every ready PR with its full head SHA and the command to land it. The same PR at the same head is never announced twice. A new head is a new announcement.

To land a PR after a yes, the PM runs on lxso2:

```sh
python3 ~/.local/share/frame-pr-shepherd/frame_pipeline.py land --pr 956 --head <full SHA from the message>
```

`land` checks everything again live and then runs `gh pr merge --merge --match-head-commit <sha>`. It refuses when the head moved, a check is not green or was cancelled, the verdict is missing, the PR has `hold`, or automation is paused. No agent ever merges.

## Recording a review verdict (workers)

Before this change, review results lived only as free text in PR bodies. The shepherd needs a machine-readable verdict tied to the exact head. After `review-loop` approves the final head, the worker runs:

```sh
echo '{"headSha":"<full head SHA>","verdict":"APPROVED","rounds":3,"models":["claude-opus-5-5"],"openFindings":0,"summary":"<one line>"}' \
  | python3 ~/.local/share/frame-pr-shepherd/frame_pipeline.py record-verdict --pr <N> --json -
```

The controller checks that the SHA is the PR's current head, that the reviewers were Opus 5.5, and that an approval has no open verified findings. Then it posts the commit status `frame-control/verified` (`success`, or `failure` for `CHANGES_REQUESTED`) on that SHA. Any later push needs a new review and a new verdict, because the status belongs to the old SHA. After a shepherd repair, the shepherd's own verify run does this.

## Safety brakes

- **`hold` label on a PR:** the shepherd leaves that PR alone: no repair, no push, no announcement, no landing. The guard is checked when a run is planned, when it starts, and again right before a push.
- **Pause:** `frame_pipeline.py pause --reason "..."` pauses everything. Paused means no repairs, no announcements and no landing. It stays paused until someone runs `frame_pipeline.py resume` or answers Resume on the pause question.
- **Auto-pause:** the tick pauses everything and tells the PM when:
  - a commit on `main` reverts a PR the shepherd landed,
  - a check fails on the merge commit of a PR the shepherd landed (main is red after an automated merge),
  - 4 repair runs fail in a row, across all PRs.
- **Guarded push:** a repair can push only with `frame_pipeline.py guarded-push`. It refuses `main`, a short SHA, a PR whose head moved since the run started, a held PR, and a paused shepherd. It pushes with `--force-with-lease` on the expected head and writes an audit line.
- **Repair cap:** 3 attempts per PR. After that the PM gets one message, and `frame_pipeline.py reset --pr N` clears the stop once a person has fixed it.

## Model failures

Only Claude Opus 5.5 runs. There is no other model family and no failover. When a run fails, the workflow asks the controller to classify the error. A used-up quota holds the lane until the reset time the error gives (1 hour, doubling, when it gives none). A passing 429 or 5xx gets one durable 4-minute wait and one retry. A run that failed for a model reason does not use up one of the PR's 3 repair attempts.

## Operating it

```sh
SHEP=~/.local/share/frame-pr-shepherd/frame_pipeline.py
python3 $SHEP status                 # paused?, each PR's decision, live runs, model lane
cat ~/.local/state/frame-control-pipeline/status.md
python3 $SHEP tick --dry-run         # what the next tick would decide, with no side effects
python3 $SHEP pause --reason "..."   # stop everything
python3 $SHEP resume
python3 $SHEP reset --pr 956         # clear a stopped PR after fixing it by hand
```

Runs show on the T3 Workflows page, tagged `frame-shepherd`. Agent threads are created in the Frame Control project and titled "Shepherd repair #N" or "Shepherd re-verify #N".

## Install or update (lxso2)

```sh
automation/install-pr-shepherd.sh
```

It copies the controller and briefs to `~/.local/share/frame-pr-shepherd/`, writes `config.json` the first time (edit it to change limits; defaults are in `DEFAULT_CONFIG`), stamps the config hash into the workflow file so the T3 server reloads it, initialises the state, and creates the `hold` label. Workflows are a T3 Labs feature; they are already on for this server because PR Hunter uses them.
