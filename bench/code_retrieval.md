# Score file retrieval on frozen checkouts

Run the offline tests with `.venv/bin/python -m pytest -q bench/test_code_retrieval.py`.
The tests create two small tasks. They check the output shape and arithmetic only.

```bash
PYTHONPATH=$PWD .venv/bin/python bench/code_retrieval.py tasks.jsonl predictions.jsonl --limit 1
```

The command uses saved responses. Omit `--limit` to read the whole manifest.
It writes two predictions per task to a new file. The summary for both modes
goes to stdout and to `predictions.summary.json` beside the predictions.
Use `--summary` to choose a different file. Both outputs must be new.
Use a new output path for each run. A failure can leave an incomplete file.
Check the exit code and row count before comparing results.

## Each task occupies one JSON line

```json
{
  "id": "cart",
  "repo": "sample",
  "language": "python",
  "org": "fixture",
  "namespace": "sample",
  "revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "query": "Where does checkout start?",
  "gold": ["cart.py"],
  "tokens": 1000,
  "latency_ms": 5000,
  "followups": [{ "op": "code.symbol", "args": { "name": "checkout" } }],
  "recorded": [
    {
      "op": "code.search",
      "ms": 4,
      "reply": {
        "results": [{ "path": "order.py" }],
        "as_of": { "commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "stale": false }
      }
    },
    { "op": "code.symbol", "ms": 7, "reply": { "definitions": [{ "path": "cart.py" }] } }
  ]
}
```

Supply an explicit gold file set or use the issue dataset fields `instance_id`,
`repo`, `base_commit`, `problem_statement` and `patch`. The existing localization
adapter uses the first 2,000 characters of the stripped problem statement
and scores paths present at the base revision. A task
with only new files needs a different evaluation. The harness refuses empty gold.
Supply the org and namespace without padding or default selectors.
Keep task identifiers unique across repositories. Record the language of the
expected change. Keep source tasks and recorded replies private.

Choose the navigation script from the task text before inspecting the patch.
The first request is always a fresh `code.search` with ten results. Static retrieval
uses that reply. Interactive retrieval uses the same reply plus up to seven
preselected follow-ups. It measures a scripted policy. It cannot measure how a
model chooses tools or the cost of the model's reasoning.

- Use `code.symbol`, `code.callers` or `code.callees` with a name from the question.
- Use `code.grep` with a pattern or `code.search` with another query.
- Use `code.read` with a path and inclusive line bounds. The supplied path earns
  no localization credit. The reply still costs time and tokens.

## Compare the first search across ranking settings

Use one manifest per assignment. Keep the task IDs, checkouts, query text, budgets,
follow-ups and server settings fixed. Add a `ranking` object to each task for the
first search only. The two optional keys are `connectivity` and `focus_paths`.
For example, compare `{"connectivity":"off"}` with `{"connectivity":"support"}`,
`{"connectivity":"pagerank"}` and `{"connectivity":"weighted"}`. To isolate the
effect of active files, hold connectivity fixed and repeat with
`"focus_paths":["src/cart.py"]` in the object. Freeze up to 20 paths from activity
available before the query. Picking them from the expected edits leaks the answer.

For replay, record the same `ranking` object with the first step alongside `op`,
`ms` and `reply`. The harness checks this declaration against the task and checks
the counters under `reply.retrieval_work`. Capture it with the request. A matching
count alone cannot establish which files were sent. The prediction retains the
counters and omits the hint list. The summary refuses a mix of assignments.
Follow-up searches use the default settings. The reader checks them for unexpected
ranking declarations and counters before counting their hits.

Read `graph_states` and `focus_states` beside recall and elapsed time. Both
include `off` and `unobserved`. For example, an exact lookup can skip the graph.
A successful graph run with candidates counts as `ran`. A completed walk without
candidates counts as `no_candidates`. The harness counts a completed walk over
sampled neighbors as `sampled` and an interrupted walk as `partial`. Focus counts
as `ran` even when `focus_swaps` is zero. When graph ranking protects candidates,
focus stays `unobserved`. Neither counter proves that the first
file changed. Keep all assigned tasks in the denominator and compare the ranked
paths for each task, including those where a stage did no work.

## Optional local run

For an approved run, add `--local` with the loopback URL of a private test server.
The client reads `LOOM_API_KEY`. A live request can incur embedding or inference charges.
This command never builds or updates an index. Set up a separate frozen index for
each repository and revision. Keep it immutable for the entire run. Some navigation
operations omit the index head. Check that the index and treatment match externally
before relying on the result. A stale or mismatched head invalidates the ranking.

## Reading the result

Each file contributes at its first appearance. Call graph edges contribute their
reported site path. Duplicate paths and unresolved edges earn no extra credit.
Hit at k means any expected path is in the first k files. Recall at k divides
distinct expected paths found by the number expected. MRR averages reciprocal
first-hit rank, with zero for a miss. The summaries include every task. They give
mean estimated response tokens and nearest-rank p50 and p95 cumulative request latency.
Group prediction rows by repository and language to compare the same cohorts.

The prediction records two milestones. `first_gold` measures calls, elapsed
milliseconds and estimated reply tokens through the first expected file.
`all_gold` measures the same costs through the last distinct expected file.
A single reply can reach both milestones, even if another file ranks first.
For a task that needs a handler and a helper, finding just the handler
earns a first hit and leaves `all_gold` null. Later revision drift clears
both milestones. The full trace still includes later requests and failures.

The summary gives hit and miss counts for each milestone. Percentiles cover
hits only. For `calls_per_hit`, `ms_per_hit` and `estimated_tokens_per_hit`,
count work through the milestone on successful traces, add the attempted
work on every miss and divide by the number of hits. No hits leaves these
ratios null. Compare the same tasks at equal coverage and check partial
replies separately. File coverage alone cannot verify an answer. These
estimates cover tool replies. Use [paired cost](code_cost.md) and
[service charges](code_service.md) for the bill.

The estimate is compact JSON characters divided by four per reply. Elapsed
time includes the request and decoding. Scoring stops at a failed, late or
oversized reply and keeps earlier predictions. The estimate includes JSON object error replies. An empty or undecodable error response has no measurable JSON cost. Degraded results, incomplete grep excerpts and requests outside index coverage count as partial. The score still includes paths returned in a partial reply.
The summaries give status counts. An incomplete or partial trace can be shorter
than a complete answer. Never infer a latency win from that difference.
