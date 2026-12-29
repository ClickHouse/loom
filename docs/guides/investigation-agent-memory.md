# Store an investigation agent's memory

An investigation agent produces several kinds of state, and Loom has a plane for each. This
page says which plane each kind goes to. A writer on the `core` MCP toolset can
call unlisted operations by name through `loom_op`.

> **Warning:** one JSON blob per checkpoint through `memory.set` breaks recall. The embedded
> text is a JSON prefix, the claim sits past the embed clip, and questions abstain.
> `namespace.audit` flags this shape; see [optimize a namespace](optimize-namespace.md).

## Hand off a support case

For a team, choose [Connect an agent](../features/integrations/mcp-clients.md#connect-an-agent)
in Settings. Give the person who confirms resolutions **Read and save** and
the investigator **Read only**. Share the case key and the writer's agent name.
Use the generated setup on its own. The manual options below cover a case
launcher that already has the key and needs automatic recall.

No code index is required. Connect the writer and reader to the same server
and team namespace. Give each its own token. The [client setup table](../features/integrations/mcp-clients.md#which-settings-do-i-need)
shows what to set for each client.

### Save the finding

Use a writer token with `toolset=coding` or `toolset=core`. Call
`loom_memory_set` with a stable key for the finding. For example, in the
team's default namespace, save this lead for a single case.

```json
{
  "memory_key": "cases/OPS-42",
  "memory_type": "semantic",
  "value": {
    "topic": "OPS-42",
    "lead": "Replica recovery stopped on a full disk. Check free space and the latest allocation error.",
    "evidence": "Recovery log, failed allocation during replica startup"
  }
}
```

Use `semantic` for findings other tickets should match. An [episodic
entry](../features/memory/writing.md) can be read by key but stays out of
memory search. Keep the lead short. Put the affected component and version,
evidence references, completed checks and open hypotheses in separate fields.
Keep sensitive material out. Give independent investigations distinct keys and
store full reports as documents.

### Choose one way to read

- **The agent chooses when to look up a finding.** Give it a viewer token and one
  plain [`/mcp?toolset=recall` entry](../features/integrations/mcp-clients.md#choosing-a-toolset).
  Check that `tools/list` returns only `loom_memory_get` and `loom_search`. Keep
  the writer connection and plugin hooks out of this session. Omit
  `X-Loom-Code-Scope` to keep repository decisions out of the results.
- **The plugin loads a known case.** Set the [Claude Code](../features/integrations/claude-code.md#one-case-per-session)
  or [Codex](../features/integrations/codex.md#one-case-per-session) plugin to memory
  mode and pass `LOOM_CASE_KEY=cases/OPS-42` for that session. Start the prompt
  with a request such as “Investigate OPS-42. Writes have stopped.” The first
  qualifying prompt naming just that case triggers one exact read. The plugin
  quotes the matching `lead` as unverified and adds nothing on a miss. It skips
  broad startup recall. Other hooks, including capture, keep their own settings.
- **The launcher loads a known case.** If the launcher already reads Loom, use
  [one lookup before starting the agent](#look-up-a-known-case-before-starting-the-agent).
  This also works for keys that lack the case ID format the plugin expects.

For the same case on plain MCP, call `loom_memory_get` once with
`{"memory_key":"cases/OPS-42"}` in the team's default namespace. Pass the
writer's `agent` when known. For a user or session key, include the writer's
`agent`, `user_id` and `session_id`. If the addressed row is missing, the lookup
can return another readable row with the same key from another writer or
session. Check the case and scope in the finding. A miss ends the exact lookup.

For a different ticket, call `loom_search` on a connection whose default
namespace holds the team's findings. For example, try
`{"query":"replica recovery failed allocation disk full"}`. Include the
component and version when known. Use a component tag shared across
incidents. An exact case tag would exclude other tickets.

### Check the handoff

Reuse only team findings. A reader with access to personal notes can get a
private note when the team key is absent. Exclude `private: true` results and
`memory.private_results` from a search. Compare the lead with current evidence.
Reuse a completed check only when its scope, inputs and evidence still match.
Always verify mutable state and required runbook checks. On a miss, conflict or
stale finding, follow the normal investigation.

### Look up a known case before starting the agent

The launcher can call `loom_memory_get` once with the reader's permissions
and the full key, such as `{"memory_key":"cases/OPS-42"}`. Pass a short,
clearly marked lead only on a matching team hit. Keep the original prompt
on a miss or private result and record errors separately. Remove any
instruction to look up the key again. If the agent needs only the case files
after this read, start it without an MCP connection or recall hooks.

Count the launcher's lookup time. A lookup before the first prompt can save
a model turn when the agent would otherwise wait for the lookup alone.
An agent that asks for the finding and the first file together may take the
same number of turns.

When evaluating a handoff, score applicable findings, misleading leads and
misses separately. Compare repeated checks, model requests, elapsed time and
cost per correct diagnosis. Check that both clients see a corrected finding
with the [shared memory checks](../getting-started/evaluate.md#shared-memory-across-clients).

## Where each kind of state goes

| The agent has…                                                                                                | Plane           | Op                                               | Shape                                                                                                                                          |
| ------------------------------------------------------------------------------------------------------------- | --------------- | ------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| a **claim** it established (an evidence finding, an answered question, a node of its model, a timeline entry) | memory          | `memory.set`                                     | one plain-text sentence or short paragraph: the claim first, then its source line; `tags` and `entities` carry the facets                      |
| a **document** it wrote or collected (notes, a report, a review body, anything over a couple of KB)           | knowledge       | `knowledge.upsert`                               | Markdown with headings, `source_uri = loom://<org>/<namespace>/<key>`; plus a one-paragraph `memory.set` row under the same key pointing at it |
| a **table** of facts with identity (PR reviews by number, catalogue nodes by id, service identities)          | records         | `memory_schema.register` + `memory.record.write` | scalar fields and an identity; a later write folds in field by field                                                                           |
| **coordination state** (a lease, a pointer for the next agent, a freeze flag)                                 | working memory  | `working_memory.set` / `working_memory.get`      | small mutable blocks read by `block_key`; never embedded or ranked                                                                             |
| a **checkpoint** it resumes from (partial results, step outputs)                                              | context blobs   | `context.offload` / `context.fetch`              | the blob with a `summary` and a `ttl_seconds`                                                                                                  |
| a **run ledger** entry                                                                                        | episodic memory | `memory.set memory_type=episodic`, or `run.*`    | one short row keyed by run id                                                                                                                  |

A small resume cursor (the ids already done) fits a working-memory block instead of a blob;
see [trace and resume](trace-and-resume.md).

For sessions that use `context.pack`, put the agent's **read contract** (how to
navigate this state) in a `profile.set` section. The `recall` toolset omits
profiles and packs. Give its reader the case key directly.

## Keys and tags

Keys are paths a person can read, shaped `<scope>/<kind>/<id>`:

```
sre/case/<case_id>/evidence/<evidence_id>
sre/case/<case_id>/question/<question_id>
sre/case/<case_id>/model/<model_id>                 (headline row + document)
sre/case/<case_id>/model/<model_id>/node/<node_id>
sre/pr-review/<repo>/<number>                       (headline row + document + record)
```

**A claim that changes is written again under the same key.** Loom keeps the versions
(`memory.history`), `memory.get` returns the current one, and `memory.list` / `memory.search`
hide superseded rows unless `include_superseded` is set. Do not mint a new key for a
revision, and do not keep an index row that names the current key: the key is the index, and
`memory.list` with `prefix=` groups keys.

Tags carry what a query filters on: `case:<id>`,
`kind:<evidence|question|model-node|pr-review|…>`, `status:<observed|answered|open>`,
`repo:<owner/name>`. `entities` carry component names. `valid_at` is when the observation
was made (when an excerpt was retrieved, when a PR merged), not when the row was written.

## Writer rules

- **Serialise once.** Send text, or the object itself, as `value`, never
  `json.dumps(json.dumps(doc))`. `memory.set` returns an advisory when a value is
  double-encoded.
- **Claim first.** Only the start of a value is embedded: the excerpt is clipped at 1,200
  characters (`EXCERPT_LIMIT` in `server/memory/domain/excerpt.py`). A claim behind a
  long excerpt is not what the vector represents.
- **Documents go to `knowledge.upsert`.** `memory.set` advises on values over
  `LOOM_MEMORY_VALUE_ADVISORY_CHARS`, and a value past the embedder's input limit is never
  embedded at all.
- **Leases and pointers go to working memory.** A key read over and over by exact key is
  coordination state, not a memory.
- **Readable keys**, never hashes, and never base64.

## Reshape a namespace that already holds blobs

Run `namespace.audit` and follow [optimize a namespace](optimize-namespace.md) (or the
`loom-optimize` skill). It reworks rows with `memory.move`, so every old key keeps answering
while the writer is changed. It deletes nothing.

## Retrieval

| Question                           | Call                                                                                                                                               |
| ---------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| "What do we know about X?"         | `search.query` with a natural-language query and `tags=["case:<id>"]`; memory and knowledge return in separate sections                            |
| "What is field F of record R?"     | `memory.record.query`                                                                                                                              |
| "Walk the model"                   | `memory.backlinks` / `memory.related` from a node row; edges are `memory.link` rows (`relation=derived_from` from a node to the evidence it cites) |
| "Where are we?"                    | `working_memory.get block_key=lease/<case>`                                                                                                        |
| "Resume attempt N"                 | `context.fetch blob_key=sre/steps/<case>/<attempt>`                                                                                                |
| "Load everything for this session" | `context.pack` with a `token_budget`                                                                                                               |

On the `core` toolset, [`loom_search`](../features/unified-search.md#loom_search)
can search memory, knowledge and conversations in one call. On `recall` it
searches memory alone by default.

## Related

- [Agent integration](agent-integration.md): what to write, from any client
- [Migrate an agent framework to Loom](migrate-agent-framework.md): move a framework's
  reads, memory and reports onto Loom
- [Writing memory](../features/memory/writing.md)
- [Knowledge](../features/knowledge.md)
- [Working memory and profiles](../features/memory/working-memory-and-profiles.md)
- [Trace and resume](trace-and-resume.md)
