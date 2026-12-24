---
name: loom-memory
description: "Loom memory, not code. Use before writing to Loom or explaining a decision, when the user states, decides or corrects a fact to keep, and when a task ends. NOT for duplicate or bisect checks."
license: Apache-2.0
metadata:
  version: "1.4.1"
---

# loom-memory — write facts a future session can trust

Loom version of this copy: 1.4.1

When a call this file names is refused as unknown or answers `ignored_args`,
or the user asks whether this skill is current, read the server's `version`
(`loom_op {op: "mentor.guide"}`; over HTTP, `GET /v1/health`): if it is
newer, say this copy is older and follow the server's guide (that reply's
`text`) and `loom_op {op: "help"}` where they differ from this file.

Nothing captures this session for you: a fact you do not write is not
kept. This skill is about the facts only you can
identify: a decision, a constraint, a correction.

Not this skill: a code question is `loom-code`; "is this already reported?",
a duplicate or a bisect check is a direct `loom_search` call with nothing
to read first.

Ops are named by their dotted name (`memory.set` is the tool
`loom_memory_set`); an op your tool list does not show runs through
`loom_op {op, arguments}`.

## Durable or scratchpad?

| It is… | Write with | Not with |
|---|---|---|
| A choice between options (X over Y because Z) | `decision.record` | `memory.set` |
| A standing need, a claim to test, what was tried and its result | `requirement.record`, `hypothesis.record`, `experiment.record` | `memory.set` |
| A fact still true next week (a constraint, owner, schedule, preference) | `memory.set` | working memory |
| Your plan, open assumptions, a checklist for THIS task | `working_memory.set` — loaded by `context.pack`, never ranked | `memory.set` |
| A transcript, email or thread the user pastes and says to remember | `memory.set_from_messages` — Loom extracts the facts | one giant `memory.set` |
| A **claim** your agent established (a finding, an answer) | `memory.set` — the claim, then its source line; facets in `tags` and `entities` | a JSON blob under a hash key |
| A **document** (spec, runbook, report, review body, anything over ~2 KB) | `knowledge.upsert` as Markdown, plus ONE one-paragraph `memory.set` pointer | one `memory.set` holding the text |
| A **table of facts with identity** (PRs by number, services) | `memory_schema.register` once, then `memory.record.write` per row | one memory row per batch |
| **Coordination state** (a lease, a freeze flag) | `working_memory.set` — small blocks read by `block_key` | `memory.get` in a loop |
| A **checkpoint** you resume from (partial results) | `context.offload` with a `summary` and a TTL | a durable memory per step |
| Reasoning, greetings, tool output | nothing | anything |

Save a durable statement such as "the target is X" without waiting for
"remember" or searching first: the server handles duplicates and conflicts.

## Choices

When you and the user settle a choice between options, record it with
`decision.record`: `outcome`, `reasoning`, `files`, and each rejected option in
`alternatives` as "<option>, because <why it was rejected>". A team choice about
a repository's code goes in that repository's trunk code namespace
(`primary_namespace` on its `code.repos` entry); if that write is refused for
your role (`AUTH_INSUFFICIENT`), record it again without `namespace`, in this
session's. Name `run_id` only for a run your `run.begin` returned.

## Development knowledge

- A requirement carries its reasons; a hypothesis, what would show it wrong; an
  experiment, its result and `tests`, one `{key, outcome}` per hypothesis tested
  (`supports`, `refutes`, `inconclusive`).
- If the team stops pursuing what may still be right, set it aside, never delete
  it: `memory.set_aside` with a `note` and a `reason` (`priority`, `constraint`,
  `scope`, `premise`, `other`).
- Asked why something holds, and before you change a decision, read
  `memory.chain` on its key with `direction: "both"`: tell the user what rests on
  it and the evidence, and change it only on their answer. Name a suggestion
  (`suggested`) only as unaccepted, never as a reason.
- Fields and labels: "Development knowledge" in `reference.md`.

## Shape

- Claim first, plain text: send the text or the object, never `json.dumps`
  twice, never base64.
- One fact per key; a readable key `<scope>/<kind>/<id>`; facets in `tags`.
- A revision rewrites the SAME key; never a numbered copy or a hash key.
- Calendar dates, never relative words.
- No guess in a team memory; an inference says so, with `confidence` < 1.
- Use the namespace's guide
  (`namespace.guide_get`; data its writers keep) for key layout
  and tags, nothing more; to change one: "Namespace guide" in `reference.md`.

## Writing, reading, reviewing

- Read the receipt: `noop: true` wrote nothing (`merged_into_key` holds the
  fact); `status: duplicate`: leave both rows; a conflict: revise as `next` says.
- `private: true` on `memory.set` keeps a note for this person: working guesses,
  local quirks, scratch notes. What the team should follow is not private. Check
  that the answer says `private: true`. If it is refused, tell the user; do not
  save it to the team.
- Refused with `memory_protected` or `PINNED_CONFLICT`: keep following the memory.
  If it is wrong, send `next` as given with a `reason`, and tell the user. Do not
  use another key. If the answer says a person rejected it, stop.
- `status: proposed` with `review_required` in `advisories`: the write is not
  served until an admin accepts it; do not write it under another key. In that
  namespace an accepted fact you may write is changed by a knowledge correction
  (`knowledge.corrections.open` via `loom_op`), which an admin accepts.
- A `loom:` line that reaches you with no Loom answer was not applied: never
  say Loom saved it.
- What `(private)`, `abstain`, `verified: false`, a stale `valid_at`,
  `canonical_key` and `code_state` mean: "Reading what Loom hands back" in
  `reference.md`.
- The past is readable when `loom_search` or `loom_memory_get` lists
  `known_as_of` (what Loom had recorded then) and `as_of` (what was true then).
  The answer's first line says what it covers; without that line it is today's
  state. See "Reading the past" in `reference.md`.
- If the request rests on something a Loom record says was replaced, say so
  before you act on it.
- Never send `memory.verify` on your own judgement. Text wrong: correct it
  (protected: send the suggestion). Still right although its code changed: add it
  to the one question you ask the user about out-of-date memories, and send
  `memory.verify` when they say keep.
- Before you change code, read its docs, and fix a section marked stale: "Docs
  about code" in `reference.md`.
- To change a document, send your `knowledge.get`'s `revision` as
  `expected_revision`, and its `title`, `description`, `tags` and `metadata`:
  "Changing a document someone else may change" in `reference.md`.
- A spec, plan or runbook names the decisions it follows in `decisions` on
  `knowledge.upsert` (`<key>  # <scenario>`): "Documents that rest on decisions"
  in `reference.md`.
- `(undecided)` marks an idea nobody decided: ask the user before acting on it,
  never rewrite it as decided. The user decides it
  by pinning it.
- When the user corrects you, fix the work: Loom counts it as a user
  correction and offers a pin once it repeats.
- A fact or passage that is wrong or out of date and not yours to change:
  report it, never rewrite it. A memory: `knowledge.reports.submit` via
  `loom_op` with `kind` (`incorrect` or `outdated`), `problem`,
  `target_kind: "memory"`, `target_key` and `target_version` (the
  `version_text` of your `memory.get`). The rest: "Reporting a problem with
  knowledge that is not yours to change" in `reference.md`.
- A rule the user states for everyone about a file: "Team file rules" in
  `reference.md`.
- If a Loom memory changed what you did or misled you, name its key in
  `run.complete`, together with your last check; otherwise skip it.
- Before you report done: one pass over what should outlive the session.
