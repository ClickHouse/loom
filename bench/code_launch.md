# Run paired issue fixes

`bench/code_launch.py plan` freezes the workload without starting a client or
contacting a server. `run` spends provider money. It needs a reviewed plan, a
spend allowance and separate provider and server grants for each assignment.
Run all commands from the repository root with the development virtualenv.

The [arm definitions](code_cost.md#capture-a-comparison) apply to both native
[client streams](client_receipts.md). Run one client image, model and effort
per study. Preassign the primary comparisons, tasks, exclusions, timeouts,
weights, cache policy, prior experience and stop rules. Use a separate study
for a different model or prior history. The order starts with a seeded shuffle,
rotates one position per task and reshuffles the task order per repetition.
Complete cycles balance positions. Repeated A sessions give a noise reference.

## Prepare the workload

Use frozen public task files and local Git stores. For the timeline tasks copy
`id`, `repository`, `base_commit`, `long` and `multi_file` from
`issue_fix_timeline/tasks.json`. Each issue file uses the
`bench/sdk_issue_resolution.py` contract. Its `instance_id`, `repo` and
`base_commit` identify the task. Put the complete instruction and bug report
in `problem_statement`. Keep the fix, future history and test oracle private.

Supply the same external grader for every arm of a task. Its JSON file names
`command` (an argument list with `{patch}` and `{output}`), `timeout_s` and
`selected_tests`. Include a test that fails on the base and passes on the
reference fix, and regression tests that pass on both. Check that contract
before approval. Use absolute command paths and pin the grading image. Only
`PATH` reaches this process. Grade the binary Git patch against an independent
clean base in an isolated test environment. Never execute the patch on the
host. The grader writes the SDK issue report with `valid`, `resolved`,
`missing_tests` and `selected_test_statuses`. Every selected test must have a
result. Missing or contradictory results leave the attempt ungraded.

The following study shows the fields. Replace the example values and paths.
Use a unique `run` per experiment. Paths are relative to the invocation directory.
The optional `location` is a one-based line on the base revision. It measures
time to the first verified source window containing that line. A pointer alone
does not verify a window.

```json
{
  "run": "pilot",
  "format": "stream-json",
  "image": "client@sha256:0000000000000000000000000000000000000000000000000000000000000000",
  "network": "isolated",
  "model": "pinned-model",
  "effort": "high",
  "cache_policy": "separate-cohorts",
  "timeout_s": 900,
  "attempt_cents": 150,
  "seed": 17,
  "repetitions": 2,
  "arms": ["A", "B", "C", "D", "E", "F"],
  "code_version": "pinned-index",
  "profiles": {
    "D": { "home": "full", "version": "shipped" },
    "E": {
      "home": "comparison",
      "version": "comparison",
      "tool_prefix": "mcp__other__",
      "read_only": true
    },
    "F": {
      "home": "candidate",
      "version": "candidate",
      "tool_prefix": "mcp__plugin_clickhouse-loom_loom__",
      "compact": true
    }
  },
  "tasks": [
    {
      "issue": "cart.json",
      "grader": "grade-cart.json",
      "checkout": "cart.git",
      "revision": "0000000000000000000000000000000000000000",
      "origin": "https://example.invalid/team/cart.git",
      "server": "https://index.invalid",
      "namespace": "cart",
      "long": false,
      "multi_file": true,
      "known_site": true,
      "location": { "path": "cart.py", "line": 8 }
    }
  ]
}
```

## Prepare the clients

Provide a local Docker image pinned by digest with the chosen executable
(`claude` or `codex`), Node, Git and test dependencies. Use a dedicated network
with egress limited to the provider and the assigned endpoints. Block code
hosts and access to other tasks. Use clean images without preinstalled
credentials or client settings. The client sees a single shallow checkout,
read-only Git metadata and an empty or copied home at `/client`.
The client can run commands in its container. Use reviewed tasks and disposable
quota-limited credentials. Keep profiles, patches and reports private.

- A gets no server grant or plugin. B and C use the same on-demand
  `coding` listing with `schema_profile=plugin&mode=code`. C adds only
  `loom-prompt-pack.mjs` on `UserPromptSubmit`. Use the indexed public remote
  as `origin` so the pointer hook can match it.
- D, E and F each take a self-contained, credential-free home template. Leave
  out profiles for arms outside the study. For `stream-json`, put the shipped
  plugin under `plugin/` in D and the candidate under `plugin/` in F.
  Optional `settings.json` supplies native options. E can use its own plugin or
  `mcp.json`. A supplied `mcp.json` selects strict MCP configuration.
  For `exec-json`, stage the installed plugin and reviewed hook settings in
  `.codex/` with its `config.toml`. Use the same model and budget controls.
  Verify endpoints and grants before approving the plan.
- For `exec-json` with C, supply `pointer_trust`, a path to a TOML fragment
  containing only the reviewed hook trust record for
  `node /client/pointer/hooks/loom-prompt-pack.mjs UserPromptSubmit codex`.
  B and C get the identical fragment. Only C registers the hook. This stream
  omits the listing and hook delivery. Treat them as unverified.
- Use a separate study with `recall_holdout: true` in D to set
  `LOOM_RECALL_HOLDOUT=100`. F alone accepts `compact: true` to set
  `LOOM_PROMPT_PLAN=compact`. Use a build that implements the selected policy.
  For a compact F profile, add `"ranking":{"connectivity":"support"}`
  to set `LOOM_PROMPT_CONNECTIVITY`. Choose `off` (the default), `support`,
  `pagerank` or `weighted`. Only a structural question can request a graph walk.
  Each attempt submits one prompt in a fresh home. It cannot consume paths
  learned on an earlier turn. The launcher rejects a focus setting. Use
  [retrieval replay](code_retrieval.md) to study explicit active paths.
  Freeze each policy in its own plan.
  Capture [observed search work](code_verdict.md#candidate-search-evidence)
  by attempt when graph ranking is on. A profile alone cannot prove use.
  Optional task field `candidate` sets a separate base URL for F. Check actual
  delivery before interpreting any contrast.

## Approve and run

```bash
umask 077
PYTHONPATH=$PWD .venv/bin/python bench/code_launch.py plan study.json > plan.json
```

Review `protocol`, the assignment order and `reserved_cents`. Grant each
assignment a fresh, externally capped allowance covering client and server
spend together. The runner reserves `attempt_cents` in full even when a client
reports no price. It also sets the native budget flag on `stream-json` and
stops after an observed overrun. It cannot enforce provider or server quotas
itself. Use independent provider caches or separate cohorts. Check observed
cache reads before drawing conclusions.

Number the plan's cells from 1. Set `BENCH_1_MODEL` for the first client,
`BENCH_2_MODEL` for the second and so on. Except in A, set the corresponding
`BENCH_1_SERVER` etc. Each client gets only its own credentials. E gets
`COMPARATOR_TOKEN`. Enforce read-only access and the same revision on that
server. Other server arms get `LOOM_API_KEY` and `LOOM_BASE_URL`. Scope each
grant to the task index and a separate memory namespace. The launcher checks
`code.index_status` for the repository, namespace and commit before the run
and after each Loom session. The indexed head must match exactly. Commit
coverage must confirm that the fast tier and all compiler tiers with watermarks
are ready. An unfinished shipment blocks the run even if the old head matches.
Freeze all indexes and disable refresh. Configure
server names reachable from both the launcher and the container.

Only after approval, set `APPROVED_PLAN` to the reviewed digest and `MAX_USD` to
the total dollar allowance. Use a fresh output directory.

```bash
PYTHONPATH=$PWD .venv/bin/python bench/code_launch.py run study.json run \
  --approved-plan "$APPROVED_PLAN" --max-usd "$MAX_USD"
PYTHONPATH=$PWD .venv/bin/python bench/code_cost.py compare run/receipts.jsonl B C
```

Each started assignment has a marker under its opaque attempt ID. The runner
consumes stdout live and keeps a receipt, patch and grader report. It keeps
nonzero exits, cut streams and timeouts. A timeout can still leave a patch to
grade. `wall_seconds` covers the launch through cleanup. `elapsed_seconds`
includes grading. `client_seconds` is the client's reported duration when
available. A failed setup, changed index or overrun stops further launches.
Review `assigned` alongside the matched pairs for any unpaired spend.

## Reconcile bills

Join the provider and server ledgers by the assignment's dedicated credentials.
Use one line per attempt in `ledger.jsonl`, for example

```json
{
  "attempt": "<attempt>",
  "client": { "complete": true, "billed_usd": "0.42" },
  "includes_children": true,
  "server": { "complete": true, "billed_usd": "0.02" }
}
```

Use `includes_children: false` with a separate `children` invoice if the parent
excludes delegated calls. Supply an explicit complete zero for a verified
empty bill. Partial charges stay visible under `billing` but leave totals
unknown. Only A has zero server spend by construction. Keep an invoice absent
when it cannot be matched. Duplicate requests or assignments and unmatched
charges stop the join.

For a rate check, include a complete `requests` list inside each invoice.
Each request names its opaque unique `request` ID, `model`, `tier`, price
`epoch`, rate `unit`, `input_includes_reads`, `input_includes_writes`,
`extra_usd` for other charges and two maps, `tokens` and `rates`. Use
`input_tokens`, `cache_creation_input_tokens`, `cache_read_input_tokens` and
`output_tokens` for both maps. Count billable reasoning once in output.
Missing prices stay unknown. Review the difference between invoiced and
calculated spend and between invoiced and client-reported totals.

```bash
PYTHONPATH=$PWD .venv/bin/python bench/code_billing.py run ledger.jsonl > billed.jsonl
PYTHONPATH=$PWD .venv/bin/python bench/code_cost.py compare billed.jsonl A F
```

Reconciliation includes interrupted assignments with only a start marker.
It keeps the original `client_reported_dollars`. On billed rows `dollars`
includes the client and any separate children, and `task_dollars` adds the
server model bill. Cost per solve uses all graded attempts. Query compute,
index builds, refresh, storage and hosting are outside the model bill.
Results are descriptive. Review missing data, cache contamination and
treatment evidence before any paired inference.

## Include setup and query compute

Add `query_compute_usd` to each ledger line, including an explicit zero where
verified. Pass `--allocation allocation.json` to `bench/code_billing.py` for a
separate summary. The file names the baseline, two reuse counts and the total
build, refresh, storage and hosting charges allocated to each arm.

```json
{
  "baseline": "A",
  "low_reuse": 10,
  "high_reuse": 1000,
  "fixed_usd": { "A": 0, "F": 3 }
}
```

The summary divides setup cost by actual graded attempts and shows both reuse
scenarios at the observed mean marginal cost. It also divides total loaded
spend by resolutions. A missing grade or price leaves that arm's totals unknown.
Break-even counts attempts and requires matched assignments and positive
marginal savings against the baseline. It assumes the same workload mix.
