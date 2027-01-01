---
title: Procedures and learnings
description: Use procedural memory to give AI agents reusable steps for recurring tasks. Find matching procedures, inspect prior runs, and review candidate lessons.
seo:
  title: Procedural memory for AI agents
---

# Procedures and learnings

Procedural memory gives AI agents reusable steps for recurring tasks and evidence from
earlier runs. In Loom, a procedure stores the steps and allowed transitions. An agent
finds a procedure for its situation, runs the steps, and reports the path and outcome.
[Reflections](#reflections) keep lessons about specific runs. The
[learnings review queue](#learnings-review-queue) holds candidate facts for a reviewer.
Typed records are in [writing memory](./writing.md#typed-records).

## Use procedural memory for a recurring task

For a recurring release check, keep the approval rules and expected test results in the
versioned runbook or skill. Use a procedure to capture the steps agents follow and the
branches they take when a check fails or needs human review.

- Before reusing a procedure, match it against the current task and check its author,
  [trust status](#matching), and prior outcomes. Have the agent check the current runbook
  revision before following the steps.
- After the task, report the path and outcome with `procedure.record_run`. Include failed
  attempts so a later agent can see where earlier runs got stuck. Use
  [learning from runs](#learning-from-runs) to inspect which paths worked and which steps
  regularly failed.

Start with the [worked procedure example](#example) to register a procedure, find it by
situation, and report one execution.

To inspect a saved procedure in the dashboard, select its namespace in **Memories**
and open the procedure by its key. The drawer shows when to use it, its steps or
workflow, and the run outcomes Loom has summarized. Open **Stored value** to see
the full procedure record.

## Procedures

A procedure is a directed graph: nodes are steps or tool calls, edges are the allowed
transitions, and each edge carries text the agent reads (`condition`, `guidance`,
`pitfalls`). Loom never executes a procedure. The agent executes and reports; Loom stores
the graph, serves the relevant part, learns from outcomes and promotes what works.

It is stored as a `procedural` memory under the key `procedure_<slug of name>`, with its
run ledger in `loom.procedure_runs`.

### Operations

| Operation              | Role   | Does                                                                                                        |
| ---------------------- | ------ | ----------------------------------------------------------------------------------------------------------- |
| `procedure.add`        | writer | Register `name`, `situation` (embedded for matching), `steps` (2–64), optional `graph`, `tags`, `metadata`. |
| `procedure.match`      | viewer | Top procedures for a `situation` (and `goal`), with graph, run stats and trust `status`.                    |
| `procedure.locate`     | viewer | The active node and the transitions up to `hops` (default 2, at most 4) ahead.                              |
| `procedure.record_run` | writer | Report one execution: node ids visited (`path`), `ok`, optional `note`, cost.                               |
| `procedure.evolve`     | writer | Fold recorded runs in: proven path, dead ends, fail-prone steps, template promotion, quarantine.            |
| `procedure.revise`     | writer | Propose a new topology; the run ledger accepts or reverts it.                                               |
| `procedure.fork`       | writer | Copy a procedure's shape from another readable namespace, without its evidence.                             |
| `procedure.list`       | viewer | Inventory by key `prefix` or `tags`.                                                                        |

Field lists: [operations reference](../../reference/operations.md#procedure).

### The graph

- Node kinds: `step`, `action` (a tool call; `tool` names it), `memory`,
  `consolidation`, `decision`, `template_ref`.
- Edge kinds: `dep`, `dataflow`, `branch`, `converge`.
- `procedure.add` and `procedure.revise` reject duplicate node ids, edges to unknown
  nodes, self-loops, cycles with no exit, and a node's run count or an edge's weight
  that is no finite number from -9223372036854775807 to 9223372036854775807.
- They reject a node or an edge in another shape too: a node with no `id`, a kind
  outside the lists above, a value its field's type cannot read, a string longer than
  its cap. Each refusal is 422 `VALIDATION_FAILED`; for another shape its message
  names where the first fault stands, with positions counted from 0 (`nodes.3.id` is
  the fourth node's id), and quotes no value of the graph.
- Caps: 256 nodes, 1,024 edges, 64 characters per node id, 128 per tool name, 2,048
  per node text, 512 per edge attribute.
- A procedure registered with `steps` only gets a linear graph with ids `n1`, `n2`, ….
  Each step is its node's text, so `procedure.add` rejects a step longer than a node's
  text the same way, naming the step's node (`nodes.1.text` for the second step).

```json
{
  "nodes": [
    { "id": "cash", "kind": "action", "tool": "check_cash_in_bank" },
    { "id": "forecast", "kind": "action", "tool": "cash_flow_forecast" },
    { "id": "raise", "kind": "action", "tool": "fund_raising_request" },
    { "id": "close", "kind": "action", "tool": "book_closing" }
  ],
  "edges": [
    { "src": "cash", "dst": "forecast", "kind": "dataflow" },
    {
      "src": "forecast",
      "dst": "raise",
      "kind": "branch",
      "condition": "projected runway below the safety buffer",
      "pitfalls": "do not stack a second request while one is pending"
    },
    { "src": "forecast", "dst": "close", "kind": "branch", "condition": "runway healthy" },
    { "src": "raise", "dst": "close" }
  ]
}
```

A `procedural` row written with `memory.set` that is not a procedure body (a non-empty
`situation` and at least two `steps`) is stored as `semantic`, tagged
`retyped_from:procedural`.

### Matching

`procedure.match` ranks by similarity of the caller's `situation` to each stored one,
across the caller's own namespaces, up to the fan-out cap (`namespace_scope="all_mine"`).
It can add:

| Term         | Effect                                                                                      |
| ------------ | ------------------------------------------------------------------------------------------- |
| Tool overlap | `recent_tools` boosts procedures whose action nodes cover them (`tool_boost`, default 0.2). |
| Goal         | With `goal`, situation and goal are scored separately and combined as a geometric mean.     |
| Utility      | `utility_weight` (default 0 = off) adds the ledger's smoothed success rate.                 |

Every match carries a trust `status`:

| Status        | Meaning                                                                                                                                                                                                 |
| ------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `template`    | Promoted: at least 5 successful runs, a success rate of at least 0.8, and a topology `evolve` no longer changes.                                                                                        |
| `exercised`   | Authored procedure with at least one recorded run, or machine-mined procedure with at least 2 successful runs and a Beta posterior failure lower confidence bound (mean − sd, floored at 0) below 0.25. |
| `authored`    | Registered and never run.                                                                                                                                                                               |
| `candidate`   | Machine-mined and not yet proven by positive run evidence: listed last, labelled `(unproven)` in `context.pack`, dropped by `include_candidates=false`.                                                 |
| `quarantined` | Its last `strike_limit` runs all failed; dropped unless `include_quarantined=true`. The next success lifts it.                                                                                          |

`templates_only=true` returns templates alone. `for_agent` shows the calling agent's own
runs; `run_stats_by_agent` breaks them down per agent, and holds the calling agent's
entry alone on a match of a copied procedure
([provenance](../provenance.md#copied-text-reaching-a-model)).

### Localised guidance

`procedure.locate` takes `memory_key` and `at` (the node id or tool just used) or
`recent_path`. It returns the active node and the transitions ahead, each with its
condition, guidance, pitfalls and how often earlier runs took it and succeeded, plus a
prompt-ready `rendered` text. With `recent_path` it marks visited transitions, sets
`looping` with the untaken `exits` on a revisit, and attaches other runs'
`failure_notes`. When `at` matches nothing, `matched=false` and `entry_nodes` say where
to start: at most 256 ids. The transitions ahead are at most 1,024 over all hops, the
first of a stored graph that holds more, and the proven path (`dominant_next`) at most
256 ids: the caps of a graph `procedure.add` and `procedure.revise` accept, so a graph
they wrote is listed whole, and one an earlier build's runs grew past 1,024 edges is cut
there. A stored graph of more than 256 nodes or 66,560 edges is
[in another shape](#a-stored-procedure-in-another-shape): `procedure.locate` matches no
node of it and lists no entry.

### Learning from runs

`procedure.record_run` appends one row to `loom.procedure_runs`: the path, `ok`, `note`,
graph `revision`, `steps_taken`, `duration_ms` and `tokens`. `run.complete` also records
a run (with an empty path) for any procedure key in `memories_used`; an agent that calls
`record_run` itself should leave the key out of `memories_used`
([runs](../runs.md)).

`procedure.evolve` folds runs newer than the `ledger_folded_through` watermark. A fold
adds an edge for a transition a run took that the graph lacks, until the graph holds
1,024 edges: past that the run still counts on its nodes and on the edges the graph has.
Once `min_runs` (default 3) are in, it:

- follows the edges with the most successful traversals as the proven path;
- flags step and action nodes no run used as dead ends (reversible);
- flags nodes and transitions whose failure rate clearly exceeds the procedure's base
  rate as `fail_prone_steps` / `fail_prone_transitions`: read them as pitfalls;
- promotes a procedure that meets the template bar;
- quarantines one whose last `strike_limit` runs all failed
  (`LOOM_PROCEDURE_STRIKE_LIMIT`, default 3; 0 = off).

### Revisions are gated

`procedure.revise` takes a full `graph` and a `reason`, keeps the statistics of surviving
node ids, serves the new graph at once, and holds the last accepted graph as
`pending_revision`. Later runs carry the new revision, and `procedure.evolve` compares them
with the accepted revision's. A revision proposed while another is still under test
replaces it (`superseded` in the history) and is judged against the same accepted
revision. Proposing the accepted graph again withdraws the revision under test, even if
that graph was once rejected. The reply's `outcome` is `opened`, `superseded` or
`withdrawn`. After a withdrawal or a revert the accepted graph serves under a new revision
number, and the gate judges the next revision on the accepted graph's runs under every
number it served under, success and cost alike.

The gate:

| Gate                         | Parameters (defaults)                                                                                                                                                                     |
| ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `gate_mode="sprt"` (default) | Sequential probability ratio test: `gate_min_drop` 0.15, `gate_alpha` 0.05, `gate_beta` 0.20, `gate_max_runs` 50, `gate_min_runs` 3.                                                      |
| `gate_mode="margin"`         | A fixed `gate_margin` on the success-rate difference.                                                                                                                                     |
| Cost                         | A revision whose successful runs cost more than `gate_cost_tolerance` (0.25) above the accepted graph's, pooled over every number it served under, is reverted (`gate_cost_min_samples`). |

The sequential test decides as soon as the evidence is strong enough. A reverted revision
goes into `rejected_revisions`, and `procedure.revise` refuses to re-propose it unless
`force=true`.

### A stored procedure in another shape

A procedure is a memory row, so the row under a procedure's key can hold `revision`,
`steps`, `tags`, `metadata`, `graph` or a run count in another shape than `procedure.add`
writes. `procedure.match`, `procedure.list` and `procedure.locate` serve such a field by
its default and the rest of the row as it is:

- a `revision` that is no integer from 1 to 4294967295 reads as 1, and
  `procedure.record_run` records its run against revision 1;
- `steps` and `tags` read as the strings of the list the row holds, and as none where it
  holds no list; the `status` still reads `mined` from `tags` held as a string or an
  object, so a never-run row that names it there stays a `candidate`;
- `metadata` that is no object reads as empty;
- a run count (`total`, `ok`) that is no integer from 0 to 9223372036854775807 reads as 0;
- a `graph` its model refuses, one that holds a node's run count or an edge's weight that
  is no finite number from -9223372036854775807 to 9223372036854775807, or one of more
  than 256 nodes or 66,560 edges, is not served on a match, and `procedure.locate` matches
  no node of it and lists no entry.

`procedure.evolve`, `procedure.revise` and `procedure.fork` over such a row are refused,
whichever of the five fields it is (`revision`, `steps`, `tags`, `metadata`, `graph`), so
no version is written over a row the reads serve by a default: each answers 422
`VALIDATION_FAILED`, reason `procedure_unreadable`, names the `fields` at fault and writes
nothing. A run count read as 0 refuses no write.

A graph that `procedure.add` or `procedure.revise` wrote holds at most 256 nodes and
66,560 edges, whatever runs were folded into it. No write adds a node to the 256 those two
accept. They accept 1,024 edges, and an earlier build's fold adds an edge for each
transition a run took that the graph lacks, with no bound: at most one for each ordered
pair of the 256 nodes, 65,536 more. A graph an earlier build's runs grew past 1,024 edges
is therefore in Loom's shape, and a `graph` of more than 256 nodes or 66,560 edges is in
another. A row with no `graph` is walked in the linear graph of its `steps` by
`procedure.locate` and by the three writes, and more than 256 steps make a graph past that
bound: `procedure.locate` lists no entry for such a row and the writes refuse it with
`steps` in `fields`, while a match serves the steps as the row holds them. `memory.set`
stores a procedure body of any number of steps, and an earlier build's `procedure.evolve`
or `procedure.fork` over one of more than 256 stored the linear graph of them: that
`graph` is past the bound too.

The row also holds the bookkeeping records its writes keep. An evolve and a revise read
them, and a fork copies no row they refuse, so the three ops refuse a row that holds one
in another shape with the same 422, the record named in `fields` after any field at fault,
and write nothing. The refusal comes before an evolve reads the run ledger, and covers an
evolve whose gate would revert the revision under test and a revise that would withdraw
it. A record that is null holds nothing.

| Record                  | In Loom's shape                                                                                                                                                                                                                                                                                                                                                                          |
| ----------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pending_revision`      | An object; one with no `prior_revision` holds no revision under test. Otherwise `prior_revision` is a revision number, `same_graph_revisions` a list of at most 16 revision numbers or null, `steps` a list of strings or null, and `graph` null or a graph a match serves.                                                                                                              |
| `revisions`             | A list of objects, each with a revision number in `revision`.                                                                                                                                                                                                                                                                                                                            |
| `rejected`              | A list of objects.                                                                                                                                                                                                                                                                                                                                                                       |
| `runs`                  | A list of at most 50 objects, each a run trace the fold reads: `path` a list of at most 128 strings, `note` a string of at most 512 characters, `ts` a string, `ok` a boolean, and `steps`, `duration_ms` and `tokens` integers from 0. For `ok` and the three integers the fold also takes a value it converts to one, such as `"3"` or `3.0` for 3. A trace can leave any of them out. |
| `baseline_revision`     | An object whose `revisions` is a list of at most 16 revision numbers or null.                                                                                                                                                                                                                                                                                                            |
| `ledger_folded_through` | A timestamp as the run ledger prints it, `YYYY-MM-DD hh:mm:ss.mmm`, or an empty string, which holds no watermark as null holds none.                                                                                                                                                                                                                                                     |

A revision number is an integer from 1 to 4294967295: a string of digits, a number
written with a fraction (`7.0`) and a boolean are none. No read fails on a record held in
another shape: a match serves the entries of `rejected` that are objects, and the reads
read no other record.

`procedure.record_run` inserts its run and then counts the runs not folded yet, which
reads `ledger_folded_through`. It refuses a row that holds that record in another shape
with the same 422 before the insert, so a refused call has recorded no run. It refuses for
no other record and for none of the five fields. `run.complete` records its run of a
procedure key in `memories_used` through the same call and does not fail where that call
is refused: it records no run for that procedure and leaves it out of
`procedure_runs_recorded`.

The check of a correction plan's `procedure` item refuses a row those writes refuse the
same way ([corrections](../../architecture/corrections.md#checks-at-submission)). The
row's writer writes it again in Loom's shape: with `procedure.add` when a name makes its
key (`procedure_<slug of name>`), and with `memory.set` of the value otherwise. A row
copied from outside Loom is written again by the import that copied it: `procedure.add`
would store it as the caller's own text. A procedure of more than 256 steps or nodes is
written again as several, each within the bound, and a `graph` of more than 66,560 edges
without its repeated transitions.

### Whose procedures a pack carries

`context.pack` and `memory.stack` add a matched procedure as steps to follow, so with
auth on they carry only procedures the calling principal wrote (the row's `actor`). A
teammate's procedure in a shared namespace is still returned by an explicit
`procedure.match`, whose matches carry `actor`. With auth off every match is added.

### Measuring whether a procedure helps

`context.pack` can withhold its top-matched procedure with probability
`procedure_explore_rate` (default 0).
The pack lists shown procedures in `procedure_keys` and withheld ones in
`procedure_keys_withheld`, so session outcomes can be compared.

### Example

```python
from loom import Agent

async with Agent(org="acme", namespace="support", agent="triage-bot") as bot:
    added = await bot.procedure.add(
        "refund request",
        "a customer asks for a refund on a paid invoice",
        ["look up the invoice", "check the refund policy window", "issue or decline"],
        tags=["billing"],
    )
    hits = await bot.procedure.match(
        "customer wants money back for last month's invoice", goal="resolve a refund"
    )
    key = added["memory_key"]  # procedure_refund_request
    await bot.procedure.record_run(key, ["n1", "n2", "n3"], ok=True, duration_ms=42_000)
    await bot.procedure.evolve(key)
```

The SDK's `evolve` sends `gate_min_runs=5` and `gate_margin=0.05` unless told otherwise.
The SDK's `add` takes `steps` only; register an explicit `graph` over HTTP or MCP.

`memory.delete` on a procedure key also deletes its ledger rows.

## Reflections

A reflection is a lesson about a run (`what_worked`, `what_failed`, `lessons`, with
`evidence` keys), stored as a `reflection` memory. It is embedded but left out of
unfiltered recall, because it is a hypothesis about process, not a fact. Read reflections
with `memory.search(memory_type="reflection")`.

- `run.complete(reflection=...)` writes the agent's own lesson ([runs](../runs.md)).
- The `reflection_distill` worker (off by default; makes model calls) labels each session
  from its digest and, when the session's run recorded them, the run's goal and final
  response. The run is the one the digest records or, when it records none, the newest run
  of the same agent, user and session. A session whose run is still active waits for the
  run to complete, up to `reflection_distill_active_run_wait_hours` after it began. Meanwhile
  it takes no label and none of the pass's `reflection_distill_max_judged_per_pass` slots:
  the pass reads past it, at most `reflection_distill_max_pages_per_pass` pages of that
  many sessions. Keep the wait shorter than `reflection_distill_lookback_days`: a session
  still waiting when its digest leaves the lookback is never labelled. It pairs confidently
  failed sessions with their nearest successful ones and distils the difference. The
  reflection it writes is a proposal, or the `duplicate` of an accepted row that holds its
  text (below), and the conflict check judges it as any write, in the
  [label scope](../../architecture/labels.md#reading-labelled-rows) of no principal: beside
  only the rows every reader of the namespace reads, so a stored reflection that carries a
  lapsed removal entry neither takes it in nor refuses it as a close pinned peer.

The contrast pass leaves out a failed session whose key, `reflection:contrast:<session_id>`,
already holds one of these rows in the namespace itself:

- the session's own reflection, whatever removal entries it carries, since the pass would
  rewrite that row;
- a reflection of another session of the same agent and user that carries no removal
  entry, which every reader of the namespace reads whatever lapses later;
- an accepted fact (`active`, `conflicted` or `duplicate`) of any agent, user, session or
  type that carries no removal entry, since the fact guard of the pass's write, a proposal,
  refuses it beside one (409 `KEY_HOLDS_FACT`).

For each session it picks, before it reads the nearest success or calls the model, the pass
asks two guards of its write, each through the guard's own read, in the label scope the
write is judged in: that of no principal, which reads the rows every reader of the
namespace reads.

- The fact guard finds an accepted fact at the key that this scope reads, such as one whose
  removal entry still holds.
- The pin guard finds a pinned `active` or `conflicted` row at the key, of the session's
  user or shared, in the reflection's scope. It reads such a row even where the scope leaves
  it out, such as one whose removal entry lapsed, or any that carries an entry while the
  org's removals are unread. Beside such a row it refuses the write whatever the reflection
  says, naming no row (409 `PINNED_CONFLICT`).

When either finds a row, the session is skipped with no model call and counted in the
pass's `keys_holding_facts`, one count for both, which does not tell a fact every reader
reads from a pinned row that some reader is not served. That is two point reads for each
picked session, both sent whatever the first finds, at most twice
`reflection_distill_max_contrasts_per_pass` a pass. A skipped session is picked again on
each pass while it stays in the lookback window, and takes one of those places each time.

Any other row at the key does not stop the pass, such as a proposal of another session that
carries a removal entry, an unpinned accepted fact whose removal entry lapsed for some
reader, or a row in the namespace's derived shadow. What the pass writes is served alike to
every reader, so a row some of them are not served must not decide whether it exists. The pass writes the
session's own reflection beside such a row once; after that, its own reflection leaves the
session out.

The pass writes every reflection under the run `process:session_contrast`, the name of its
actor, an id the server [reserves](../runs.md#ids-the-server-reserves) so that no caller's
run takes these reflections as its own. A reflection whose text matches word for word an
accepted row at another key that every reader reads, such as the session's earlier
reflection moved to that key, is then stored at the session's own key as that row's
`duplicate`, as any run's write is ([writing](./writing.md)). Merged into that row, it would store nothing at the key, and
the pass would call the model for the session again on every pass.

## Learnings review queue

A learning is a candidate fact with its supporters (`supporter_count`, `supporters`,
`confidence_avg`, `rationale`, `source_kind`), waiting for a person to decide. Loom
records the reviewer's choice and never makes it. Any candidate other than a bot's rule
(below) is written by your own process to `loom.learnings_queue`.

Extraction files one kind of candidate itself. With assistant-turn learnings on
(`LOOM_MEMORY_EXTRACT_AGENT_LEARNINGS`, off by default), a rule a bot states about its
own behaviour in a conversation becomes an `assistant_turn` candidate for that agent
(`agent`), never a memory ([extraction](./extraction.md#rules-the-assistant-states-about-itself)). The candidate
row holds the rule and no user's words. Each session that states the rule adds a row to
`loom.learnings_supporters` with that user's own quotes. When the candidate is listed,
`supporter_count` is the distinct end users, `supporter_sessions` the distinct
sessions, `supporter_writers` the distinct principals that wrote those rows (a token
not pinned to one user can send any `user_id`, so many users from one writer is one
source), and the `rationale` the earliest remaining supporter's quotes. Support never
promotes it; promoting it publishes the rule to the namespace's knowledge, tagged
`agent:<agent>`. `context.pack` with `include_knowledge`, `memory.stack`, `loom_search`
and `memory.ask` serve it to that agent's reads for every user and leave it out of other
agents' reads. Over HTTP, a namespace-wide read (agent `*`, the `memory.ask` default)
is served every bot's rules, and a read under no agent (`-`, the `loom_search`
default) is served no rule promoted for a named bot. Over MCP an unnamed `agent` is the
client's (`claude-code`, ...), so those reads serve that agent's rules. A rule for
every agent is served to every read. A token pinned to one end user
(`read_user_id`) acts as the agent it names, never the body's `agent`; any other token,
an `own_user` token without a pin included, acts as the body's `agent`. A token Loom mints with a
`read_user_id` pin names no agent, so it files no bot's rule and is served no rule
promoted for a named bot. `knowledge.search` is not filtered by agent: any agent that
can read the namespace finds it there.

A user erasure deletes that user's supporter rows, and their quotes with them. A
candidate left with no supporter is deleted when pending. When decided, it keeps its
status row with the rule blanked, so a rejected rule never comes back as pending.

`learnings.quality` counts the conversation seeder by default, since it reports
extraction quality; pass `source_kind="assistant_turn"` for the bot rules.

| Op                  | Role   | Does                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `learnings.list`    | viewer | Candidates by `status` (`pending` by default, `promoted`, `rejected`) and `source_kind`.                                                                                                                                                                                                                                                                                                                                                    |
| `learnings.review`  | admin  | `decision` `promote` or `reject`, with `reason`. `destination`: `memory` (the shared zone for a supporters candidate, a namespace row under the approver's `user_id` for a conversation-seeded fact, the agent's `user_id` '-' row for a bot's rule), `knowledge` or `both`; unset, `knowledge` for a bot's rule and `memory` otherwise. A `definition` candidate is refused for `memory` and `both`: it is promoted with `memory.promote`. |
| `learnings.quality` | viewer | Per-namespace pending / promoted / rejected counts and the approve ratio.                                                                                                                                                                                                                                                                                                                                                                   |

`learnings.list` and `learnings.review` are served over HTTP and not over MCP: the SDK
(`bot.learnings`) and `loom learnings` reach them. From a terminal,
`loom learnings list --namespace <ns>` lists the candidates that wait and
`loom learnings show <id>` prints one whole. `loom learnings accept <id>` stores it, in
the place `--destination` names (`memory`, `knowledge` or `both`),
`loom learnings reject <id> --reason "<why>"` rejects it, and
`loom learnings rewrite <id> --from <file>` stores your own text in place of a curator's
draft. The three print what they would decide and send nothing until `--apply`; a
curator's draft is accepted and rewritten with `--sha256`, the hash `show` printed.

A promotion to `memory` carries the candidate id, so
[`memory.lineage`](./history-and-provenance.md#lineage) traces it back to the candidate.
Reviewing a candidate again with the decision it already holds is a no-op; rejecting a
promoted candidate marks it rejected and leaves what the promotion wrote (delete a
knowledge promotion's `learning://<candidate_id>` document with `knowledge.delete` to
stop serving it). A bot's rule whose last supporter was erased answers 404, as a missing
candidate does. Field lists:
[operations reference](../../reference/operations.md#learnings).

## Settings

| Setting                               | Effect                                                                                                                                                          |
| ------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_PROCEDURE_STRIKE_LIMIT`         | Consecutive failed runs before quarantine ([Workers](../../reference/configuration.md#workers)).                                                                |
| `LOOM_REFLECTION_DISTILL_*`           | The reflection distillation worker ([Consolidation](../../reference/configuration.md#consolidation)).                                                           |
| `LOOM_MEMORY_EXTRACT_AGENT_LEARNINGS` | Off by default: extraction files the assistant's rules about itself as `assistant_turn` candidates ([Extraction](../../reference/configuration.md#extraction)). |

## Limits

- **Evolve is explicit.** Nothing folds the ledger on a timer; call `procedure.evolve`
  after runs land.
- **A path must name real node ids** of the stored graph.
- **The graph keeps the last 50 traces**; aggregate run statistics survive truncation.
- **Forked procedures start without evidence.**
- **A fork's copy does not say where its original is.** The copy's value keeps in
  `forked_from` the original's revision, digest, template flag and run statistics, who
  forked it, why and when, and not its org, namespace or key: every read of the copy serves
  the value. The fork's answer carries all three for its caller, who read the original, and
  the fork's audit row names the original's namespace only to a reader of it ([reading the
  trail](../observability/audit.md#reading-the-trail)).
- **A fork into another namespace is read as copied text.** Its row stores `imported`, or
  `external` for a source read as `external`, whatever class the source's row stores; a
  fork inside one namespace keeps a `derived`, `imported` or `external` class its source
  is read by. The fork's answer names the class its row stores in each of those cases, so
  over MCP its `name` and `steps` are fenced as a later read of the copy fences them
  ([provenance](../provenance.md#copied-text-reaching-a-model)).
- **A labelled namespace forks no procedure out.** With sign-in on, `procedure.fork` from a
  namespace with a [default label](../../architecture/labels.md#default-label) into another
  namespace is refused with 422 `VALIDATION_FAILED`, reason `source_labelled`: the fork
  carries no label.

## Related

- [Runs](../runs.md): `run.complete`, `memories_used` and reflections.
- [Working memory and profiles](./working-memory-and-profiles.md): how `context.pack`
  shows procedures.
- [Namespaces and sharing](../namespaces-and-sharing.md): the shared zone a supporters
  candidate promotes into.
- [Knowledge](../knowledge.md): where a bot's rule promotes by default.

Definition drafts from knowledge gaps and query history are visible only to namespace
admins, including their queue counts and lineage. Approving one publishes its complete
value, including supporting SQL and the tables and columns the source read for it, to
namespace readers. See [definition
drafts](../../architecture/definition-drafts.md) for source setup, review conflicts and
interrupted promotion.

See [Using retrieved guidance](history-and-provenance.md#using-retrieved-guidance) for the next step on a maintained result.
