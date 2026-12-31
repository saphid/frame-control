# Meta library install progress

This measures browser work from clicking **Install** through completion and the
Android inventory refresh. It also reports the first library render separately.
The timings cannot tell us how long a real installation takes.

## Reproduce

Use Node.js 22 or newer, `playwright-core` resolvable by Node, and Google Chrome
with its sandbox enabled. Run from the candidate checkout. Set `BASE_DIR` and
`CANDIDATE_DIR` to the two source roots. Each needs `ui/index.html`, `ui/app.css`
and `ui/store-ui.js`. The benchmark reads the Apps markup, stylesheet, store
module and job loop directly from each tree. It needs no app build or server.

Use an offline Linux environment. Set `OFFLINE` to an executable that runs its
arguments in a network namespace with only loopback. If the dependency lives
outside the checkout, set `NODE_PATH` to its containing `node_modules`.
Use a short private temporary path for Chrome's profile sockets.

```bash
set -euo pipefail
umask 077
run=$(mktemp -d)
mkdir "$run"/{home,config,cache,data,state,runtime,tmp}
meta_progress_bench() {
  env -i PATH="$PATH" NODE_PATH="${NODE_PATH:-}" LANG=C.UTF-8 HOME="$run/home" \
    XDG_CONFIG_HOME="$run/config" XDG_CACHE_HOME="$run/cache" XDG_DATA_HOME="$run/data" \
    XDG_STATE_HOME="$run/state" XDG_RUNTIME_DIR="$run/runtime" TMPDIR="$run/tmp" \
    "$OFFLINE" nice -n 10 node bench/meta_progress.cjs "$BASE_DIR" "$CANDIDATE_DIR" "$@"
}
meta_progress_bench 5 > "$run/pairs.jsonl"
meta_progress_bench 5 --controls > "$run/controls.jsonl"
```

Keep the JSON Lines files from successful runs. A pair count of zero runs only
the audit. Each side gets a fresh sandboxed headless Chrome process and profile,
an offline page, and synthetic API replies. Runs are serial. The first round
visits visible, away, then queued, each with 25, 200 and 1,000 apps. The first
pair runs base first. The starting side alternates by case and reverses for
each case on the next round. The starting case advances one place per round.

## Read the results

- **Audit** runs once per case before timing. Each sequence checks one account
  read, one library read, one install, one queue read, 20 running replies, one
  terminal reply and one Android read. Queued adds four waiting replies, giving
  25 job GETs instead of 21. Away hides Browse after the click and restores it
  after completion. Both sides must agree on final list HTML. `full` records
  [GET count, rows, busy, waiting, Android requested] at each list assignment.
  `changes` records [GET count, added, removed] for direct child mutations.
  `postClickRows` excludes the initial insertion. `terminalRows` covers the last GET.
- **Sample** contains both sides in recorded order. Wall times in milliseconds
  include reply delivery, microtask draining and forced layout. `polls` ends with
  terminal cleanup and the refreshed inventory. `work` in the summary sums click,
  all polls and restore. `includingLoad` also includes the first render.
  `taskMs` is the CDP TaskDuration delta using thread ticks across the wider
  evaluation, including fixture setup and checks. Mutation instrumentation is
  absent during timing.
- **Summary** reports [median, minimum, maximum] across pairs for each side
  and for paired savings (base minus candidate). Ratios divide medians and are
  omitted below 1 ms on either side. `steady19` sums the 19 running updates
  after the first. `worstSteady` takes their maximum within each sample.
- **Controls** use 200 visible rows in three separate cases. `cpu4` requests
  fourfold CPU throttling. `delay` includes a 150 ms wait on GET 10. `retry`
  drops GET 10 and recovers on the next poll, for 22 GETs. The missed poll
  counts toward total work and is excluded from the 19 successful updates.

The job timer advances manually. The separate queue timer stops after its first
read. Browser startup, page setup, hiding Browse, navigation, paint, normal
1.5-second waits, network, transfer and headset work are outside the wall
measurements. Home updates, logging and notifications are stubbed.
