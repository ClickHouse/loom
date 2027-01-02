---
description: Hand work between AI agents with durable task inboxes, owner-controlled acceptance, claim leases, and a record of decisions and outcomes.
seo:
  title: Task inboxes and handoffs for AI agents
---

# Tasks, decisions and policies

Three planes sit beside memory for coordination between agents, and questions join the first two. Every op is callable by name on any MCP listing;
which ones the `all` listing shows is set out in [MCP toolsets](../reference/mcp.md#toolsets).

| Plane          | Answers                                                               | Ops                 |
| -------------- | --------------------------------------------------------------------- | ------------------- |
| Task inbox     | "This work belongs to another agent. How do I hand it over?"          | `inbox.*`, `task.*` |
| Decisions      | "What did we decide in a case like this, why, and did it work?"       | `decision.*`        |
| History policy | "May this agent do this now, given what it just did?"                 | `policy.*`          |
| Questions      | "I need a person to choose. Who answers, and does it hold next time?" | `question.*`        |

**The owner decides.** Loom stores the mode an owner sets and applies it. It never promotes a poster to trusted, never
auto-accepts a triaged task, and never moves a policy rule from shadow to enforce. Where Loom offers evidence (a
poster's history, a rule's shadow ledger), a person or the owner agent reads it and changes the mode. An automatic
trust change would let a writer earn its way past a gate by gaming the signal it watches.

## Task inbox

Each agent has a durable queue. A poster can write into an inbox it cannot read. The inbox owner sets how far to trust
each poster. A claimed task has one owner at a time. Agents pull their work; an optional signed webhook only says
"pull now". The inbox and task operations are [experimental](../reference/status.md#operations).

```mermaid
sequenceDiagram
    participant S as Sender (public-bot)
    participant L as Loom inbox private-bot
    participant R as Receiver (private-bot)
    S->>L: task.create (kind, brief, disclosure)
    Note over L: policy: deny / review / auto
    R->>L: task.pull (long poll)
    L-->>R: claimed task + fence
    R->>L: task.heartbeat (fence)
    R->>L: task.complete (fence, outcome)
    S->>L: task.updates (since_seq)
    L-->>S: events: accepted, claimed, done
```

### Statuses

```mermaid
stateDiagram-v2
    [*] --> triage: untrusted poster (review)
    [*] --> todo: trusted poster (auto)
    triage --> todo: task.accept
    triage --> wont_do: task.wont_do
    todo --> in_progress: task.pull / task.claim
    in_progress --> done: task.complete
    in_progress --> failed: task.fail
    in_progress --> deferred: task.defer
    in_progress --> blocked: task.block
    in_progress --> todo: lease expired
    deferred --> todo: resume_at / task.resume
    blocked --> todo: task.unblock
    failed --> todo: task.reopen
    wont_do --> todo: task.reopen
    cancelled --> todo: task.reopen
    done --> [*]
```

- `task.wont_do` (owner) and `task.cancel` (owner, or the poster while nobody owns the task) apply from any unfinished
  status. A finished task (`done`, `wont_do`, `failed`, `cancelled`) answers 409 `TASK_TERMINAL`.
- `task.reopen` (owner) moves `failed`, `wont_do` or `cancelled` back to `todo`.
- Every move off `triage → todo → in_progress → done` carries a `reason`.

### Register an inbox

An admin of the owner namespace registers the inbox and sets trust per `(poster, kind)`:

```python
from loom import Agent

async with Agent(org="acme", namespace="private", agent="admin", api_key=ADMIN_TOKEN) as a:
    await a.tasks.register_inbox(
        "private-bot",
        owner_agent="private-bot",
        posters=["sa:public-bot"],  # may post without holding the namespace
        accept_disclosure=["confidential", "internal"],
        default_lease_seconds=1800,
        max_attempts=3,
    )
    await a.tasks.set_policy(
        "private-bot",
        poster="sa:public-bot",
        kind="security_finding",
        mode="review",
        require_evidence=["inputs.finding_id", "inputs.test"],
    )
    await a.tasks.set_policy("private-bot", poster="sa:public-bot", kind="*", mode="deny")
```

| Mode     | A task from this poster and kind…                                           |
| -------- | --------------------------------------------------------------------------- |
| `deny`   | is refused with 403 `TASK_POSTER_DENIED`.                                   |
| `review` | lands in `triage` until the owner agent or a person accepts or declines it. |
| `auto`   | lands in `todo`, ready to pull.                                             |

- With no row, the inbox owner and a writer on the owner namespace post `auto`; anyone else posts `review`.
- A row keyed on an agent label grants `auto` only to a writer on the owner namespace, because the caller picks its
  label. Key outside posters on their service-account subject (`sa:<name>`).
- `require_evidence` names brief fields a create must carry; a 422 names the missing ones.
- Disclosure levels are `confidential`, `internal` and `public_ok`. A task with a level the inbox does not accept gets
  a 422 naming the accepted values.

`inbox.register` arguments:

| Argument                        | Default     | Meaning                                                         |
| ------------------------------- | ----------- | --------------------------------------------------------------- |
| `default_lease_seconds`         | 1800        | Lease a claim gets unless the pull asks for another.            |
| `max_attempts`                  | 3           | Expired leases before the task is blocked on a person.          |
| `max_defers`                    | 5           | Defers before the task is blocked on a person.                  |
| `triage_escalate_after_seconds` | 14400 (4 h) | Age at which an unanswered triage item is escalated, once.      |
| `webhook_url`                   | empty       | Receives a signed wake-up notice when the inbox has new events. |
| `webhook_secret_ref`            | empty       | Environment variable holding the webhook signing secret.        |

`webhook_url` is an `http` or `https` URL whose host resolves only to public addresses:
each delivery resolves it, refuses loopback, private, link-local (cloud metadata) and
multicast addresses, connects to the address it checked (the name stays the `Host`
header and TLS SNI) and follows no redirect. `webhook_secret_ref` must name one of the
inbox org's own variables, `LOOM_WEBHOOK_SECRET_<ORG>__<NAME>`: ORG is the org id
with lower-case letters upper-cased, digits kept and every other byte (upper-case
letters included) written `_` and two hex digits (org `acme-corp` →
`LOOM_WEBHOOK_SECRET_ACME_2DCORP__ALERTS`, `acme_corp` → `ACME_5FCORP`), NAME is
letters and digits.
`inbox.register` refuses any other name (422), and a row that names one is never read,
so no tenant can have Loom sign with another tenant's secret. No two org ids share an
ORG part.

### Post a task

```python
async with Agent(org="acme", namespace="public", agent="public-bot", api_key=PUBLIC_TOKEN) as a:
    out = await a.tasks.create(
        "private-bot",  # the target inbox
        kind="security_finding",
        title="Out-of-bounds read in the JSON reader",
        brief={
            "objective": "confirm and file in the private repository",
            "inputs": {"finding_id": "f-77", "test": "json_oob.sql"},
        },
        disclosure="confidential",
        idempotency_key="f-77",  # a retried create lands once
    )
    out["task"]["status"]  # "triage", or "todo" when the poster is trusted
```

Two creates by one poster with one `idempotency_key` store one task, even when they race: they run one at a
time under a lease on the key, each answers with the task, and only the one that stored it says `created=true`.
A key is its poster's own: another poster's create with the same key stores its own task. A retry of a create
that was cut off after storing its task writes the `created` event it left out; its missing lease row is the
lease sweep's to write, so the task is claimable after the sweep's 60 s grace and one more pass. When the first
create's own event still lands (it was cancelled mid-insert), the two share one deduplication token and the
readers (`task.history`, `task.updates`, `/v1/task/watch`, webhooks) keep only the first, so a task is created
once in its history and in each cursor's delivery. A create that waits more than 10 s for another with its key
answers 409 `PRECONDITION_FAILED`, and 503 when the lease store (Keeper) does not answer; retry either.

Under the Postgres authority a task is one Postgres row that carries its lease: a create is one insert, and a key
another create stored first answers with that task, so no create waits on a lease or leaves its `created` event out.
Text Postgres cannot store (a NUL character or a lone surrogate) in a field a task stores answers 422 before the
write, naming the task column that would hold it: the caller's `agent` is stored as `from_agent`, `owner` and
`last_actor`. A task whose org, inbox, poster and idempotency key take more than 2,560 bytes in UTF-8 together, more
than Postgres indexes, answers 422 and writes nothing, naming `idempotency_key` when a shorter key would fit and
`from_subject` otherwise.

`namespace` is the poster's own; the first argument names the inbox. `create` also takes `priority` (default 3),
`deadline`, `not_before`, `origin` and `parent_task_id`. A task with `not_before` is `todo` but hidden from `pull`
until then, which is how a bot keeps its own "retry later" backlog. A team posts a finished task's result to the
issue its `origin` names with [a receiver it runs](../guides/post-task-results.md).

| Refusal                                 | Answer                                                 |
| --------------------------------------- | ------------------------------------------------------ |
| May not post but reads the inbox        | 403 `AUTH_INSUFFICIENT`                                |
| May neither post nor read it            | 404 `RESOURCE_NOT_FOUND`, as for an unregistered inbox |
| Policy denies this poster or kind       | 403 `TASK_POSTER_DENIED`                               |
| Disclosure not accepted                 | 422, with the accepted values                          |
| Brief misses a `require_evidence` field | 422, with the missing field names                      |
| Brief over 256 KiB                      | 422 `VALIDATION_FAILED`, naming `brief`                |

A brief or an outcome is measured as compact JSON in UTF-8, and `task.update`, `task.complete` and `task.fail` hold
it to the same 256 KiB. `task.accept` takes `constraints` of up to 8,000 characters that keep the brief within it.
A poster name is at most 512 characters, in `inbox.register`'s `posters`, `inbox.policy_set`'s `poster`, the dev-mode
`from_subject` of `task.create` and `task.updates`, and `task.list`'s `posted_by`. A task stored with a larger brief
or outcome still reads, moves and finishes, and an inbox that lists a longer poster name still takes posts from a
token with that subject; an edit that sends such a value back is refused (422), as is an accept with constraints on a
brief that has no room for even empty ones.

The kind `namespace_reminder` is reserved for the
[reminder Loom posts](../architecture/stewardship.md#reminders), and the kind `question` for
[`question.ask`](#questions): `create` with either is refused with 422.

### Pull, work, finish

```python
async with Agent(org="acme", namespace="private", agent="private-bot", api_key=PRIVATE_TOKEN) as a:
    async for task in a.tasks.stream("private-bot", kinds=["security_finding"]):
        fence = task["fence"]
        try:
            result = await work(
                task["brief"], heartbeat=lambda: a.tasks.heartbeat(task["task_id"], fence=fence)
            )
            await a.tasks.complete(task["task_id"], fence=fence, outcome={"issue_url": result.url})
        except Exception as e:
            await a.tasks.fail(task["task_id"], fence=fence, reason=str(e)[:500])
```

- **Long poll.** `task.pull` and `task.updates` wait up to 30 s (`wait_seconds`). A create on the same server process
  wakes a waiting pull at once; one on another replica is seen within about 2 s.
- **Leases and fences.** A claim gets a lease and a `fence` token that every owner write presents. `task.heartbeat`
  extends the lease. When a worker dies, the `task_lease_sweep` worker returns the task to `todo`, and after
  `max_attempts` expiries blocks it on a person. A stale fence gets 409 `TASK_FENCE_STALE`. A claim stands only
  when the task, read again after the claim wins its lease, is still `todo` at that fence; otherwise the claim
  gives the lease back as it found it. Each sweep also puts right a lease row a race left out of step with its
  task: a `todo` or triage task with no row gets one, an idle or expired row takes its task's fence (a claim cut
  off after winning leaves one a fence ahead), and an ended task's row goes. It skips rows written in the last
  60 s, which may belong to a create or reopen still in flight; a row the reconcile wrote back for a task a
  cancel was ending goes in the first pass after its 60 s grace. A cancel that lands between a claim's lease
  and its status write is overwritten by the claim, which leaves the task `in_progress`; this race predates
  the reconcile and is not closed by it.
- **Under the Postgres authority** a claim, a pull, a heartbeat and every other move is one `UPDATE` of the task's row,
  guarded on what its call read: the fence and owner for an owner's write, the version for the rest. A move whose guard
  finds the task changed writes nothing and runs again from a new read, so it answers as a call made after the other
  one; one that finds it changed three times answers 409 `PRECONDITION_FAILED`. `task.pull` names `postgres` as its
  `backend`. The claim, heartbeat, pull and defer keep the inbox row for `LOOM_TASK_INBOX_CACHE_SECONDS` (5 s): an edit
  of its lease length, default claimant or defer cap made on another process reaches them within that time. The sweep
  moves every due task in batches, and there is no lease row to put right. With `LOOM_RETENTION_ENDED_TASKS_DAYS` set
  (7 or more; 0 keeps every task), the `tasks_pg_retention_sweep` worker deletes the tasks that ended more than that
  many days ago; their events stay in the history.
- **Other moves.** `task.defer` (with `resume_at`), `task.block` (`blocked_on`: `sender`, `human`, `external`),
  `task.wont_do`, and `task.progress` (a note, no state change).
- **Triage.** `task.pull(status="triage")` returns review items unclaimed; decide with `task.accept` or
  `task.wont_do`. A poster may not accept its own task (403 `TASK_SELF_ACCEPT`). Nothing expires or auto-accepts a
  triaged task.

### Follow the outcome

The sender reads its own tasks' events with a cursor:

```python
upd = await a.tasks.updates(since_seq=cursor, wait_seconds=30)
for ev in upd["events"]:  # accepted, claimed, done, wont_do, blocked, ...
    reconcile(ev)
if upd["events"]:
    cursor = upd["next_seq"]  # save only after reconcile succeeds
```

A crash between the read and the save replays events, so `reconcile` must tolerate repeats. The cursor stays about
3 s behind the newest events so a row still landing on another replica is not skipped.

`task.history` reads one task's events, oldest first, at most 1000 a call. `truncated` says the task has more:
`since_seq` set to the last event's `seq` reads the events after it. A page holds the events stored when it is read,
with no lag, so the next page can pass over an event of a running task that was still landing: follow a task that is
still moving with `task.updates`.

### Operations

| Group                     | Ops                                                                                                                      |
| ------------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| Inbox setup (admin)       | `inbox.register`, `inbox.policy_set`, `inbox.principals`; `inbox.list`, `inbox.policy_list` (viewer)                     |
| Posting (sender)          | `task.create`, `task.updates`, `task.cancel`                                                                             |
| Working (owner)           | `task.pull`, `task.claim`, `task.heartbeat`, `task.progress`, `task.complete`, `task.fail`, `task.defer`, `task.block`   |
| Triage and repair (owner) | `task.accept`, `task.wont_do`, `task.unblock`, `task.resume`, `task.reopen`, `task.update`, `task.reassign`              |
| Reading                   | `task.get`, `task.list`, `task.counts`, `task.history`                                                                   |
| Questions                 | `question.ask` (writer, the asking agent), `question.answer` (writer of the inbox's namespace) ([questions](#questions)) |

The Python SDK exposes them as `agent.tasks`. Over MCP, `?toolset=tasks` lists the ones a working agent uses:
`task.pull`, `task.create`, `task.complete`, `task.fail`, `task.wont_do`, `task.defer`, `task.heartbeat`,
`task.updates`, `task.list`, `task.get`, `inbox.list`, `run.active`, the state of the runs an orchestrator
started ([active runs](runs.md#active-runs)), and `question.ask`.

The dashboard's **Tasks** page lists every inbox of the namespace, with tiles for what needs a person, rows grouped by
next step, Accept / Won't do inline, and a panel per task (`task.update` with `if_match_version`). A writer moves a
task through every transition the state machine has: from the panel's buttons (Start is `task.claim` under a one-day
lease held by `loom-ui`; Mark done and Fail are `task.complete` / `task.fail`, fenced with the current lease), or by
dragging a row or card onto another group, which runs the one-step move there (into To do accepts, unblocks, resumes
or reopens; into In progress starts; into Waiting blocks; into Closed marks done or won't do). Groups a task cannot
reach in one step are dimmed while it is held. The page answers and dismisses questions too
([answering on the Tasks page](#answering-on-the-tasks-page)), and a task's `origin` that is an `http(s)` address is
a link.

Inbox settings pick posters from the identities Loom already knows in the org (`inbox.principals`, admin). Every
person administers a namespace of their own, so the picker answers only from the namespaces a grant, a service
account's claim or the inbox names that its caller reads: it lists the holders of a grant on one, the service accounts
whose claim names one, a `*` service account whose creator such a grant shows, the subjects the ledger saw calling in
one in the last 30 days with a call that succeeded (a person who reaches it through a group among them), and the
inbox's listed posters, each with the namespaces and roles it holds among those. A principal known only through a
namespace the caller cannot read is not listed, and `truncated` counts only the principals shown. `last_seen` is a
principal's newest such call, null when there is none; a call the ledger files with the labels of the row it reached
counts only for a caller served those labels. A namespace whose reach cannot be read is left out, and `degraded`
carries `identity: principals_unverified`, which names no namespace.

`inbox.list` with `mine_everywhere` lists, beside the inboxes the namespace owns, every inbox of the org the caller
may post to, by name: one whose owner namespace it may write, or whose posters list names it. Its `limit` counts the
inboxes listed, and the inboxes the caller cannot post to change nothing in the answer.

From a terminal, `loom tasks list --namespace <ns> --inbox <name>` lists an inbox's unfinished tasks and
`loom tasks show <task_id>` prints one, with `--history` its events. `loom tasks accept <task_id>` moves a task in
triage to todo, `loom tasks complete <task_id>` finishes it as done, `loom tasks dismiss <task_id> --reason "<why>"`
closes it as `wont_do`, and `loom tasks reassign <task_id> --to <inbox> --reason "<why>"` cancels it and posts its
copy to another inbox; each writes at once. `loom tasks inboxes` lists the inboxes the namespace owns. Every command
takes `--namespace <ns>`. Posting a task is `loom call task.create` and registering an inbox is
`loom call inbox.register`.

### Settings

| Setting                             | Default | Effect                                                                                                                       |
| ----------------------------------- | ------- | ---------------------------------------------------------------------------------------------------------------------------- |
| `LOOM_TASK_LEASE_SWEEP_ENABLED`     | true    | Runs the sweeper: expired leases, deferred tasks reaching `resume_at`, stale triage, lease rows out of step with their task. |
| `LOOM_TASK_WEBHOOK_DELIVER_ENABLED` | true    | Posts one signed notice per new event batch to an inbox's `webhook_url`.                                                     |

See [configuration: task inbox](../reference/configuration.md#task-inbox).

## Decisions

A decision record holds a choice that matters later: a vendor, an architecture, a policy exception.
`decision.record` takes `category`, `scenario`, `reasoning`, `outcome`, `alternatives`, `confidence`, the keys it
was `caused_by` or `influenced_by`, and the keys of the facts it `depends_on`. It writes:

- a typed record of the built-in `decision` schema;
- a searchable memory row of type `decision` under the same key;
- an edge from each `caused_by` / `influenced_by` key to the decision;
- a `depends_on` edge from the decision to each `depends_on` key. When a memory at one of those keys changes, reads of
  the decision name the change. The answer lists in `depends_on_unknown` the keys no memory was ever written at (check
  them for a typo) and in `upstream_not_live` those with no live row, with the key that replaced each where one did.
  Naming a key again writes its edge again, which settles its note, listed in `notes_settled`. A `depends_on` edge
  that fails to write fails the call with `DEPENDS_ON_NOT_LINKED` after the decision is recorded: the same call again
  restates the decision and writes the edges.

A decision is served to every reader of its namespace and rendered into pull requests, its review records' notes and
reasons are served to the namespace's writers, and neither carries a per-item label. So `decision.record`,
`decision.outcome` and a `decision.review` correction, note or reject reason sent from a run that read documents served
through their own access lists ([access lists](../architecture/access-lists.md)), or by a writer within
`labels_token_run_window_s` of such reads, are refused 422 `derived_from_mirror` and write nothing: save the text with
`memory.set`, which keeps or labels it for those documents' lists
([labels](../architecture/labels.md#decisions-and-user-corrections)). A review of a per-item decision is checked
against the documents other than its own item instead ([text drawn from
documents](#reviewing-per-item-decisions)).

`decision.review` with `action: correct` and `dry_run: true` checks the review, whether the correction's text may be
stored and what it changes (`no_change`, `key_change`), and answers the decision as it stands with `dry_run: true`,
storing and recording nothing. The blacklist and the other checks of the new version run on the save alone, so a dry
run that passes can still be refused there. Any other action refuses `dry_run` with reason `dry_run`. **Edit and
confirm…** sends the dry run once, at the first change, and a dry run refused for its text shows **Saving will be
refused** before the save, with the documents the refusal names.

The edges carry no text of the decision: their `evidence` is `["decision.record"]` and their `explanation` is empty.
An edge names no class, so `memory.provenance` of the memory at its other end would serve a decision copied from
outside Loom unfenced ([provenance](provenance.md#copied-text-reaching-a-model)); the decision's text is read at its key.

A decision recorded in a repository's trunk code namespace also reaches MCP `loom_search` from a checkout of that
repository, for a caller who may read the namespace ([unified search](unified-search.md#reading-the-memory-section)).

The memory row's value is one statement,
`<scenario>. Decided <outcome> because <reasoning>. Rejected: <alternative>; …`, then `Realized: …` once
`decision.outcome` has recorded one. The category is not in it: it stays on the record and in the row's
`decision:category:<category>` tag, which is what a filter by category reads. A reasoning that is the outcome word for
word (case, whitespace and the closing punctuation aside) records a ban or an invariant stated with no reason: the
statement reads `Decided <outcome>.` and `context.pack` gives no `because`. Every part is stored as the record keeps
it, whole within the record's limits (scenario 2,000 characters, outcome 1,000, reasoning 4,000, realized outcome
2,000, up to ten alternatives of 300 each). A longer alternative is cut at a space, or between two CJK characters, and
ends in `…`, so no half name reads as a file. A statement can run to about 12,000 characters. `memory.for_file` shows
it whole, or names it when it would pass the block's ceiling, and search embeds its excerpt, the first 1,200 stored
characters less its ` (#<key>)` suffix, so it opens with the scenario; a longer statement is also stored as chunks,
which search reads too.

`stage` is `decided` (the default) or `proposed`: an option put forward and not yet chosen or built, such as a proposal,
a plan or an action item. A proposed decision's statement reads `Proposed <outcome> because <reasoning>.` and its row
carries the `decision:proposed` tag, so the pre-edit block and search present it as a proposal. A proposed ban keeps its
`constraint` tag: the pre-edit block still shows it first, worded as a proposal, and reads `Proposed <outcome>.` when no
reason is stated.

The stage is kept on the row, not the record: `context.pack` lists a proposed decision as `→ proposed: <outcome>`, and
`decision.precedents` and `memory.chain`'s `seed_decision` answer its `stage`, read from the tag on the row that holds
the record (a decision whose outcome is recorded reads as decided). A user's profile leaves a proposed decision out
until it is recorded as decided or its outcome is recorded
([structured profiles](./memory/working-memory-and-profiles.md#structured-profiles)).

`decision.outcome` drops the stage, since an outcome records that the decision was acted on: the statement then reads
`Decided … Realized: …`. Recording the decision again with `stage: "decided"` drops it too. `decision.record` ignores a
caller's own `decision:proposed` tag; `memory.update`, which replaces a row's tags, edits the tag like any other, and
the readers follow it.

A `loom decisions extract` run keeps the stage of a row the document still states ([Extract decisions from a
document](#extract-decisions-from-a-document), **Stage**), so a proposal later marked accepted keeps its rows proposed.
Mark such a decision decided by sending the body a `--dry-run` reports for it (it carries the extractor's identity, so
it replaces the row) with `stage: "decided"`, record its outcome with `decision.outcome`, or delete the document's
extracted rows that are not frozen ([the frozen rule](../architecture/decision-lineage.md#the-frozen-rule)) and
extract it again, which reads every row's stage afresh.

- **Checks**: the blacklist reads every stored field in full; the sensitivity and the attribute labels read the stored
  category, scenario, outcome, reasoning, alternatives and realized outcome (not the people fields or `run_id`,
  which the row never holds).
- **Files**: `files` sets the row's files as on `memory.set`; unset, they are detected from the stored fields, never
  from the realized outcome. `memory.for_file` serves the decision before an edit of a file it names, as it is,
  `(pinned)` when pinned and `(source changed)` once tagged `source-changed`
  ([how the block reads](../concepts/memory.md#tags-entities-and-files)). With `include_taken_up`, a decision of a
  namespace the caller took up prints on one capped line headed `Decision (namespace "<namespace>", by <author>, …)`.
- **Source**: `source_resource_id` and `source_class` set those columns as on `memory.set`; `source_resource_id`
  cites the document the decision was taken from.
- **Outcome**: `decision.outcome` keeps the row's files, source, declared class and the caller's tags, and stores
  `imported` over a row that stores no class or one Loom does not know. It drops the `decision:proposed` tag, sets
  the `decision` tags again and works out the server's `sensitivity:` and `attribute:` labels again. It keeps the
  record's other fields, but a value the record stores that its field refuses, such as a `confidence` that is no
  finite number, is left out: the new version stores that field `absent`, and the version it replaces keeps it.

A decision is identified by its key, not its text. The write-time conflict check never merges a decision into another
decision's row, files it as a duplicate of one, lets one replace it or lets a pinned one refuse it, however alike they
read; a close decision under another key is flagged as a conflict, unless it says the same in another repository. A
decision recorded for a user is checked against that user's decisions only, as any write that names its user is
([how a write is judged](memory/conflicts-and-refusal.md#how-a-write-is-judged)). The conflict resolver may later
retire one of a close pair it judges an update of the other; that is recorded as `memory.auto_supersede`, and
`memory.restore` undoes it.

`category` plus `scenario` identify a decision. Deciding the same scenario again supersedes the earlier record
(`superseded_prior=true`); history keeps it. The key is derived as a record's identity key is (see [typed
records](memory/writing.md#typed-records)): a scenario in any script records, and a category or scenario with no
letter or digit (punctuation, symbols or marks alone) is refused with 400 `MISSING_IDENTITY_FIELD`. A decision
recorded again word for word writes the same statement, which `memory.set` takes as a restatement: it reinforces the
row, and a pinned decision accepts it. The restatement compares the statement's bytes, so a row stored under another
statement form is revised rather than restated by the same fields, whether they come from `decision.record` or from
`decision.outcome`, which rebuilds the statement too. A row whose value is locked refuses either with 423 `LOCKED`
until the lock ends or is released; an attested row takes the write, and its attestation reads stale until
`memory.verify` binds it again; a pinned row refuses `decision.record` until it is unpinned, and the pin is set again
only through a pinned write (`memory.set` with `pinned: true`, or `memory.pin`), while `decision.outcome` keeps the
pin. An outcome for a decision that is not pinned itself, but whose key is pinned in another agent's or session's row,
or in a shared one, is refused with 409 `PINNED_CONFLICT`. When a pinned decision is decided otherwise, by its writer,
under another agent or session of the same user, or by anyone when the pinned decision is shared, the call is refused
with 409 `PINNED_CONFLICT` and nothing is written; an admin unpins it with `memory.unpin` first. A user's own pinned
decision refuses no other user's. The new record holds only what the new decision states: fields it leaves out, and an
earlier `realized_outcome` or `success`, are not carried over, whether it is written by `decision.record` or
`memory.record.write`. A `decision.outcome` without `success` keeps the record's verdict.

The record holds the text of its last writer, the agent, user and session that recorded it, so a delete of that
writer's decision row retires it; an expired row still counts as live. Another identity's row under the same key was
superseded in the record plane and does not keep the record.

- **Retires the record**: `memory.delete` or `memory.delete_version` of the writer's decision row, including
  `memory.apply` with `action="delete"`, which deletes through `memory.delete_version` (under Postgres through
  `memory.delete`, held to the version the call names); `memory.move` with `keep_redirect=false`, which tombstones the
  source row itself; the row a `conflicts.resolve` `contract` tombstones; `memory.dedup_resolve` for the side it
  tombstones; `blacklist.add` with `sweep=true` and `blacklist.sweep`. `memory.chain`, `decision.precedents` and
  `decision.outcome` stop serving it, and `memory.record.history` shows the last version with `status="tombstoned"`.
  Two retirements that race can each write a tombstoned version, so history may list the tombstone twice.
- **Supersedes the record**: a `decision.record` that names the key in `supersedes` and retires every row of it that
  still stands ([superseding a decision](#superseding-a-decision)). `memory.record.history` shows the last version with
  `status="superseded"`, and the record is not deleted.
- **After a retirement**: a reversible automatic retirement can be restored, but this revives the row without the
  record; call `decision.record` again. A row moved with `keep_redirect=false` is no longer a decision: its new key
  has no record, and `decision.record` with the same category and scenario records it again under its derived key.
- **Leaves the record active**: a delete of another identity's row; `memory.clear` and `namespace.rollback`, which
  tombstone rows another way; `memory.move` with `keep_redirect=true`, whose redirect row still counts as the
  writer's live row under the old key; a `memory.set` under the writer's identity that rewrites the key with another
  `memory_type`; the expiry sweep's tombstone of an expired writer row; a supersession of the writer's row, by the
  conflict resolver or by a `conflicts.resolve` `revise` that keeps another row, after which `decision.outcome` answers
  not-found for it.
- **A record with no decision row**: `memory.record.write` on the `decision` schema writes the record alone.
  `decision.outcome` answers not-found for it; record decisions with `decision.record`.
- **`memory.chain`**: serves an active record as `seed_decision` only while a served row of type `decision` (active or
  conflicted, within its validity, and not expired unless its `on_expire` is `demote`) stands at its key. When the key
  holds no served row, it answers 404 `NOT_FOUND`: after `memory.clear` or `namespace.rollback`, after a `memory.move`
  with `keep_redirect=true` (its redirect row is a `duplicate`), after a supersession of the writer's row, once the
  writer's row expires with `on_expire` `tombstone`, and for a record written alone. A writer's row that expires with
  `on_expire` `anonymize` answers 404 until the expiry sweep anonymizes it. Under the ClickHouse memory authority the
  `anonymized_history_scrub` worker then deletes the decision's record with the text below the shell row the sweep
  leaves, and neither `memory.chain` nor `memory.record.query` serves a record of the decision
  ([writer-set expiry](memory/retention-and-erasure.md#writer-set-expiry)). Under the Postgres memory authority the
  worker does not run. When the key holds only rows of another type, as after a `memory.set` that rewrites the key
  with another `memory_type`, `seed_decision` is null.
- **`decision.outcome`**: writes under the record's writer, keeping a pinned row's pin, and answers not-found when
  the writer's row is not live. Its row write is conditional on the row it read: it answers 409 `PRECONDITION_FAILED`
  when the decision changes during the call or another conditional write holds the key, and, under the ClickHouse
  authority, 503 when the key's lease store is unreachable; call it again. A re-record that keeps the decision's text
  leaves the row's value as it was, so the outcome also checks the writer's record before its row write and again
  before its record write, and answers the same 409 when it moved; caught at the second check, the row holds the
  outcome's statement and outcome tags until the call is made again, and that call counts as a restatement of the
  row. The condition is on the row's value, not its pin or status: a `memory.unpin` or a supersession that lands
  between the outcome's read and its write is undone, as the outcome writes the row pinned and serves it again.

| Operation             | Role   | Does                                                                                                                                                                                 |
| --------------------- | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `decision.record`     | writer | Record a decision, its causal edges and the facts it depends on; supersede up to 5 decisions it replaces.                                                                            |
| `decision.precedents` | viewer | Semantic search over past decisions (at most 25), optionally by `category`, `with_outcome_only` or the decision filters, in the call's namespace and up to 10 readable `namespaces`. |
| `decision.outcome`    | writer | Record `realized_outcome` and `success`; credit or charge the memories the deciding run used.                                                                                        |

`memory.chain` reads a decision's chain, up to 4 hops over every relation from any row: `why` reaches what the row rests
on and the evidence about it (what caused a decision and the facts it depends on), `impact` what rests on it (what the
decision caused and the decisions that depend on it), and `both` walks each. It serves each row with its kind and
status, and answers a decision's record as `seed_decision`. From a decision it also follows the decisions of other
scopes it restates or revises and its versions ([a decision's history](#a-decisions-history)). A row copied from outside
Loom names its `source_class`, and over MCP its excerpt and type are fenced as data; a link's sentence leaves out the
text of a copied row and names one of no kind `memory` ([copied text](provenance.md#copied-text-reaching-a-model)). A
question's panel and `loom memory chain` read it. Read a decision's chain before changing or reviving it.
`loom memory chain <key> --impact` prints what rests on it, and
without the flag why it holds, one sentence per link
([a worked example](../use-cases/development-knowledge.md#5-read-why)).

Pass the `run_id` the decision was made under: `decision.outcome` finds the memories to credit through that run's
`memories_used` ([runs](runs.md)).

```python
rec = await agent.decision.record(
    category="storage",
    scenario="retention for raw transcripts in the support namespace",
    reasoning="Replay needs 30 days; legal hold is handled by export, not by retention.",
    outcome="keep transcripts 30 days",
    alternatives=["keep forever", "7 days"],
    confidence=0.8,
    influenced_by=["policy/legal/hold"],
)
prior = await agent.decision.precedents("how long do we keep transcripts?", category="storage")
await agent.decision.outcome(rec["memory_key"], "no replay gaps in the quarter", success=True)
```

`decision.precedents` searches the call's namespace and, with `namespaces`, up to 10 more namespaces the caller can
read; a name the caller cannot read refuses the call with 403. The search runs in each namespace, the rows are merged
by similarity and `top_k` counts them all. Each row names its `namespace` and the `record_id` of the record version it
reads: a later decision on the same key supersedes that version, which stays readable by its id. A server a release
behind searches `namespace` alone and names `namespaces` in `ignored_args`, and the Python SDK raises
`NotAppliedError` for it.

### Filtering decisions

`decision.precedents` and `memory.list` keep only the decisions that pass the decision filters, each ANDed with the
others and with the op's own filters:

| Filter           | Keeps the decisions                                                                                                      |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------ |
| `owner`          | the person owns: a person address (`entity:<kind>/<key>`) or an email a Loom account holds verified                      |
| `decision_maker` | the person made, named as `owner` names one                                                                              |
| `origin`         | mined from a `meeting`, `chat`, `email`, `issue` or `document` through a source still read or kept, or `recorded` ones   |
| `since`, `until` | said at or after, or at or before, the time (ISO 8601 with an offset): a decision's `valid_at`, else when it was written |

```python
from datetime import UTC, datetime

mine = await agent.decision.precedents("retention", owner="dana@example.com")
met = await agent.decision.precedents("how long do we keep transcripts?", origin="meeting")
# applied: memory_type served as decision
listed = await agent.memory.list(since=datetime(2026, 3, 1, tzinfo=UTC))
```

- **A person** is matched through the people tags of the decisions that link them ([who decided, who owns
  it](#who-decided-who-owns-it)): the keys your own access finds at the person address, or those of every spelling the
  directory ties verified to the account that holds the email, a deactivated account's included. A decision that names
  the person as a name alone links no one and is not kept. Any other value, a name among them, is refused before
  anything is read with `reason` `person_filter_format`, naming both forms: a decision row serves `owner_address` and
  `decision_maker_address`, and `knowledge.get` of a discussion serves each participant's `person`. A person Loom
  cannot identify keeps no decision, so the answer is the same empty page as for one who owns or made none. A decision
  whose sensitivity is `high` is not kept either: a list, a count and a search serve it without its people
  ([who decided, who owns it](#who-decided-who-owns-it)).
- **`recorded`** keeps the decisions `decision.record` wrote and mined decisions whose sources are all gone; a mined
  origin keeps a decision while one of its sources of that origin is still read or kept.
- **The served `origin`** is the source that speaks for the decision, whose quote it serves: a source of the text
  the decision serves before a source of an earlier version, then its live sources before its kept ones before the
  others, among those one that holds a quote before one that holds none, then the latest said. A source whose change
  waits for a reviewer is none, for the filter as for the served origin. A meeting decision restated later in a chat
  serves `chat` under `origin="meeting"`, unless an erasure emptied the chat's quotes, and a mined decision kept by
  `recorded` because its sources are all gone serves the origin of a gone source.
- **`top_k`** of `decision.precedents` counts the decisions the filters keep.
- **`memory.list`** lists decisions only under a filter: sent with no `memory_type`, a filter narrows the list to
  `decision` and the answer says so in `applied` (`field` `memory_type`, `served` `decision`, `reason`
  `decision_filters`); sent beside another `memory_type`, it is refused with `reason`
  `decision_filters_need_decisions`. `total` counts what the filters keep. A list at another time refuses them.
- **During an upgrade**: a server a release behind ignores the filters: `decision.precedents` answers with every
  decision and `memory.list` with every row its other filters keep, and each names the filters in `ignored_args`; the
  SDKs raise their not-applied error.

### Superseding a decision

Recording the same category and scenario again supersedes that key's decision. A decision that replaces decisions
under other keys names them in `supersedes`: up to 5 decision keys of the call's namespace.

```python
rec = await agent.decision.record(
    category="storage",
    scenario="retention for raw transcripts in every namespace",
    reasoning="One retention rule replaces the per-namespace ones.",
    outcome="keep transcripts 30 days everywhere",
    supersedes=[rec["memory_key"]],
)
rec["superseded_keys"], rec["supersedes_skipped"]
```

Each named decision's rows that the caller may retire leave `superseded`, with the new decision's row as their
successor, and the key's record closes `superseded` once no row of it stands. The caller may retire the namespace's
own rows (no user and no session) and their own (their user, in no session or the call's session). The answer lists
the keys it superseded in `superseded_keys`, and each other key in `supersedes_skipped` with a `reason` and a
`message`:

| `reason`        | When                                                                                                                                                                                                                                                                                                                                                               |
| --------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `unknown`       | No live decision you can read is at the key: none was recorded, every row is deleted or retired other than behind this decision, the key is outside your read scope, or the text is no decision key. One message covers each case, so the answer never says that a decision you cannot read exists.                                                                |
| `same_key`      | The key this call records.                                                                                                                                                                                                                                                                                                                                         |
| `not_permitted` | A decision of another person, or of another of your sessions, is live at the key (its writer supersedes it); a row is pinned or locked (an admin unpins it with `memory.unpin` or unlocks it with `memory.unlock`); or a row stands above the new decision (attested, or from a more trusted source), and both go to review; or the new decision waits for review. |

The rows that may retire do even when another writer's row keeps the key live; that key is answered `not_permitted`
and its record stays active. Each retirement is recorded as `memory.auto_supersede` with reason
`decision_supersedes`, and `memory.restore` brings a row back without its record.

- **A proposal**: with `stage: "proposed"` the call is refused with 422 `VALIDATION_FAILED`, reason
  `supersedes_proposed`, and nothing is written. A proposal supersedes nothing.
- **A decision waiting for review**: where [the review rule](memory/writing.md#the-review-rule) is on, a decision
  recorded for the whole namespace by a writer who is not a person is stored as a proposal, which no read serves until
  a person accepts it. It supersedes nothing: every named decision key other than its own is answered
  `not_permitted`, and each named decision stays served. Once the decision is accepted, the same call again restates
  it unchanged and supersedes.
- **A failure after the write**: the call answers a 5xx naming the recorded key, with `operation` `decision.record`:
  503 `BACKEND_UNAVAILABLE` when the store did not answer or did not confirm a retirement, a server error's own code
  and detail (its `retry_after_s`, a timeout's bound), otherwise 500. The same call again re-records the same text,
  which changes nothing, and supersedes. When the call changed its own decision's claims, the failure's detail carries
  `resting_documents` and `resting_documents_total` and its message names the documents resting on it: the same call
  again changes nothing, so it names none. A failed `depends_on` edge (`DEPENDS_ON_NOT_LINKED`) carries them too. A
  client that resends the failed call on its own (the Python, TypeScript, Go, Rust and Ruby SDKs do by default for a
  5xx of an idempotent op such as `decision.record`) gets the resend's answer, which names none of them:
  `memory.backlinks` on the key lists them.
- **The same call again**: a key whose rows already left behind this decision is answered in `superseded_keys` again,
  so a call that failed after some rows retired still closes the key's record and names its resting documents.
- **A server a release behind** names `supersedes` in `ignored_args` and supersedes nothing; the Python SDK raises
  `NotAppliedError` for it.

When a call changes a decision that documents rest on ([resting on decisions](living-documents.md#resting-on-decisions)),
the answer names them: a key it superseded, or its own key when the scenario, outcome, reasoning or alternatives
changed. `resting_documents` lists up to 20 of those documents you can read (`namespace`, `source_uri` and `title`),
`resting_documents_total` counts those you can read among the first 1,000 in (namespace, source_uri) order, and `next`
ends with a sentence that names them: tell the user, and update the documents you wrote. `decision.outcome` answers
the same two fields and the sentence when the realized outcome or `success` changes. Before a change,
`memory.backlinks` on a decision key lists the documents that rest on it, up to its `limit`. A document counts only
when you can read its namespace.

In the dashboard, a decision's memory drawer reads `memory.backlinks` when it opens and lists the documents resting on
it under **Documents resting on this (n)**, each opening on the Documents page, with `and n more` past the 20 it lists and a
`+` on the count at 1,000. **Copy key** copies `<namespace>/decision:<hex>`, the form a document's `decisions:`
frontmatter takes for a decision in any namespace ([naming the decisions](living-documents.md#naming-the-decisions)).

### Setting a decision aside

A decision the team stops pursuing while it may still be right is set aside: superseding names the decision that
replaces it, and setting aside names a reason and no successor. An approach is recorded as a decision, `proposed`
while it is tried and `decided` once it is adopted, and an option never tried stays in its `alternatives`. When the
team drops an approach that still worked, `memory.set_aside` keeps why:

```python
dropped = await agent.decision.record(
    category="ingestion",
    scenario="Event ingestion",
    outcome="ingest events through a streaming queue",
    reasoning="it keeps up with peak load",
    stage="proposed",
)
await agent.call(
    "memory.set_aside",
    memory_key=dropped["memory_key"],
    reason="constraint",
    note="infra budget cut",
)
```

The decision is served as `(set aside: a constraint, "infra budget cut", 15 Dec)`, never as refuted, and reads carry
the set-aside in `kind_state` beside its `stage`. When the budget returns, `memory.set_aside` with `restore: true`
brings it back. A decision dropped because something it rested on changed is set aside with the reason `premise`
and that row's key as its note, which is what the dashboard's **Set this aside too** writes under an upstream note
([a worked example](../use-cases/development-knowledge.md#4-settle-the-note)).

A set-aside decision stays findable and ranks below current rows of equal relevance. `memory.for_file` prints it on
one capped line and never marks it `binding`, and the session primer leaves it out
([labels](../concepts/memory.md#labels)). Every row resting on it through `depends_on` or `derived_from` gets a
`set_aside` upstream note. The reasons, who may set a row aside and what its note may hold are in
[set aside, not refuted](../concepts/memory.md#set-aside-not-refuted).

### How a decision was answered

A decision record holds how its answer reached Loom and whom it was for, in three fields the server sets:
`answered_via`, `addressed_to` and `question_id`. `decision.record` answers the first two, and `decision.precedents`,
`memory.chain`'s `seed_decision` and `run.get` read all three on each decision.

| `answered_via`             | How the answer came                                                                                                                                                                                                     | Stored when                                                                                                                                |
| -------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------ |
| `in_session`               | The run's person answered in the agent's session                                                                                                                                                                        | a `decision.record` call over HTTP with `answered_via: "in_session"` and a `run_id` that names a run of the caller in the call's namespace |
| `mcp`                      | An agent recorded it over MCP                                                                                                                                                                                           | every `decision.record` call over MCP, whatever the body says                                                                              |
| `agent_http`               | A client recorded it as consumer `loom-cli-agent`, which speaks for an agent                                                                                                                                            | every `decision.record` call whose consumer is `loom-cli-agent`, whatever the body says                                                    |
| `dashboard`, `cli`, `http` | A person answered a question from the dashboard or from a terminal (`cli`, consumer `loom-cli`, which [`loom questions`](#from-the-command-line) sends only at a person's terminal), or another HTTP client answered it | never from a `decision.record` body                                                                                                        |
| `''`                       | Not known                                                                                                                                                                                                               | every other call                                                                                                                           |

`dashboard`, `cli` and `in_session` mean a person answered; `mcp`, `agent_http` and `http` mean an agent or another
program did. A reader reads a stored value it does not know as `''`.

- **In the session**: `in_session` is stored only when the run's person, the principal its live state names, is the
  caller. A run of another person, a run with no live state, a service account's run and every call on a server
  without sign-in store `''`. The decision is then for that person (`addressed_to` is `human:<subject>`, case-folded),
  and its `decision_maker` is the token's principal, whatever the body names.
- **Not stored as sent**: a call whose `answered_via` is not stored finds it in `ignored_args`. `addressed_to` and
  `question_id` are never read from a body; a body that sends `addressed_to` finds it in `ignored_args` too.
- **Question**: `question_id` names the question task a decision answers. `decision.record` stores none.
- **Outcome**: `decision.outcome` keeps the three fields as the record holds them.
- **Not authorization**: `answered_via` is provenance. No access check reads it.

A namespace whose `decision` schema was registered before these fields existed gains them, as optional fields of the
same schema, on its next `decision.record` or `decision.outcome`.

### Who decided, who owns it

`decision.record` takes three people fields: `decision_maker`, who decided, a person or an agent; `owner`, who carries
the decision out; and `due`, the date the owner committed to. The record stores each with a basis, how the field is
known, which the server sets:

| Basis      | Stored when                                                                                                                                                                        |
| ---------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `self`     | The decision maker is the writer: the call sent none, so the calling `agent` stands in, or it names the agent or the caller, as `question.answer` does for the person who answers. |
| `reviewed` | A person sent the field from their own signed-in session.                                                                                                                          |
| `stated`   | A turn the call names in `evidence` states the field, or a mined conversation's quote does.                                                                                        |
| `field`    | A mined issue thread's head names its one assignee, and no quote names an owner: a lead a person confirms.                                                                         |
| `asserted` | Any other field sent: an agent or a program sent it, and no evidence states it.                                                                                                    |

A call under the extractor's own name (`loom-decisions`), such as a body a `--dry-run` reports, stores no decision maker
when it sends none or sends that name: the extractor stands in for no one, so the `self` basis does not apply.

An owner or a due date not sent is not stored and has no basis. The answer serves the fields as stored, each with its
basis, in `people`, and every decision row of `decision.precedents`, `memory.chain`'s `seed_decision`, `run.get` and
`decision.review_queue` carries them; a queue row of a decision whose sensitivity is high leaves them out, its
`decision_maker` `""`, as it blanks the outcome. A field not stored is left out, except `decision_maker`, which is `""`
when no one is known. Every read that serves rows of any type carries them on a decision too (`memory.get`,
`memory.get_by_id`, `memory.search`, `memory.list`, `search.query`'s memory section, `context.pack`, the worklist and
the other row reads), read from the decisions' records in one statement per namespace, and leaves out every field not
stored, `decision_maker` included; a read of the records that fails leaves them all out and names
`decision_trust: people_unread` in `degraded`, and a read that serves a decision without `origin`, since it could not
work it out ([where a decision came from](#where-a-decision-came-from)), serves it without them too. A person's kept
version of a decision carries the people fields of the shared version's record only while the reader may read that
shared version and it holds the same id: beside a shared version of another id, or one the reader may not read, it
carries none of them, and its `use_guidance` names no `people_unconfirmed`. A `fields` whitelist that names none of
them reads no record for them, and one that names only them reads no lineage, and for a kept version the head of its
shared version beside the records; a search
reads them for every decision hit, and `search.query`'s `fields` leave them out of the answer alone. One that keeps
`owner` or `decision_maker` keeps its basis beside it, which the prompt fence reads to tell a name a source gave from
one a writer gave. A row whose read reads them names in `source_class` the copied class their record is read by
(`imported` or `external`), as a decision row does, where a copy wrote that record under a row written in Loom, so the
fence reads a name the record's writer sent as copied text. It names that class also where the record names no one or
`search.query`'s `fields` leave them out of the answer, and a row whose read reads none of them names its own class
([provenance](provenance.md#copied-text-reaching-a-model)). A `conflicts.list` row reads its records within 40 ms and
names its memory's class alone when that read did not answer, and when its record stores no class, which is read by
the row's: the fence reads a conflict row's people as copied text, beside any basis and with none. A decision the
extractor recorded names no decision maker unless a quote of its conversation says who decided
([a conversation's decisions](knowledge.md#a-conversations-decisions)).

A read that serves a decision whose sensitivity is `high` without its value writes no audit row, and serves it without
its people fields and its check flags too. `memory.list`, `conflicts.list`, `namespace.worklist` and `memory.inspect`
leave the people fields out of such a row, under a `fields` whitelist that names them too, and serve its `check_flags`
empty, as the review queue does. `memory.related` and `memory.timeline` list no `high` row; a decision labelled `high`
after they located it is served the same way. `memory.get_by_id` with `omit_high_value` answers the same way too, serves
the decision's `quote` with an empty `text` and decides its `use_guidance` with no people and no check flag, while its
`review_kinds` still name a `people_lead`. The review queue row of such a decision, which lists the reviews it waits
for, keeps `people_unconfirmed` in its guidance. The row names its own class in `source_class`, since it carries no
people of its record, and keeps its key, its id, its type, `sensitivity`, `origin` and `confirmation`. `memory.get`,
`memory.get_by_id` without `omit_high_value` and `memory.evidence` serve the decision's value in a read that is audited,
and its people and check flags with it.

The people tags of such a decision (`decision:owner:<key>`, `decision:maker:<key>`), which name its owner and its
decision maker by their person keys, follow the same rule. `memory.list`, in either order and at another time, and
`memory.proposals` serve a `high` row's `tags` without them, and `memory.history` does on a version it returns without
its text, of a key with a `high` version. These filters keep no `high` decision: `owner` and `decision_maker` on
`memory.list`, on its counts and on `decision.precedents`; a `tags` filter of `memory.list`, today or at another time,
or of `memory.proposals` that names a people tag, whatever else it names; the `tags_any` and `tags_all` of a
`memory.apply` filter or of a copy rule's conditions that name one; and the `tags` of a `governance.declassify` filter
that name one, on its dry run and on its confirm. `memory.apply` acts on such a decision by its key (`target.keys`),
`governance.declassify` by its `items`, and a copy rule copies no `high` memory. `memory.inspect`'s `top_tags`,
`namespace.taxonomy`'s tags and an `insights.query` report that reads the `tags` of `memory` count a `high` row under no
people tag, and the worklist kind `decision_owner_inactive` counts and names no `high` decision. The SQL views
`sql_v1_memories` and `sql_v1_memory_history` show a `high` row's `tags` without them ([SQL
surface](../reference/sql-surface.md)), and a memory webhook whose `require_tag` is a people tag is sent no event of a
`high` decision ([writing](memory/writing.md)). A call that names a person in one of these filters leaves the statement
count and the bytes read out of its `Server-Timing`. So does a `memory.for_file` whose `tags` name a people tag, and
under hard tags that name one a `memory.ask` or `memory.brief` that follows an entity by key and a `memory.search` that
reads an `anchor_first` or `recent_first` tier. The reads that serve the value serve the `tags` whole. The review queue
lists a `high` decision under every kind it waits for but `owner_inactive`: that kind lists and counts no `high`
decision, and no read names it in such a decision's `kinds` or `review_kinds`. The `owner_unadmitted` kind judges the
owner of a `high` decision by its item's list at each read, whether or not the owner left. A list of the
`owner_inactive` kind leaves the statement count and the bytes read out of its `Server-Timing` too, and so does a
writer's `namespace.worklist` once the directory holds a person who left with a person key. The queue's
`participant_mine` and `participant_items` take a `high` decision whose people tags name the caller: they match the
person keys of the caller's own identity, which no field of the call sets.

- **Linked people**: a `decision_maker` or `owner` that is an email a Loom account holds verified, or a person's address
  (`entity:<kind>/<key>`) whose record you can read, links the person: the record stores the value with the person's
  keys, and the decision's memory row carries a people tag per key. Any other text is stored as a name and is not
  linked, so typing a name never links a decision to a person. `people.unlinked` in the answer names the people fields
  stored as a name alone, a `self` decision maker excepted. A decision row, `memory.get` and `memory.get_by_id` also
  serve `decision_maker_address` and `owner_address`: the linked person's address as your own access resolves it, left
  out when the field is a name, no record you can read holds the person, or the lookup failed. A read of many rows of
  any type, `memory.list` and `memory.search` among them, serves no address, and the `owner` and `decision_maker`
  filters take one. When a lookup fails, `degraded` holds `decision_people: person_unread`.
- **Evidence**: each `evidence` entry names a stored meeting or chat document by `source_uri`, in the call's namespace
  or another readable `namespace` (`@me` for your personal collection), and one `turn` (from 1) or one `offset_ms` in
  its recording. The server reads the turn and its neighbours, or the turns within 30 seconds of the offset, at most
  6,000 characters of them, the turn named or said at the offset first. It asks the model which words state each sent
  field; a field is `stated` only when those words are found in the turns, run to 12 characters or more with a word
  beyond the value and the speakers' names, and name its value: every word of the name, or the due date itself. No turn
  says a person address, so a field sent as one is not asked about and stays `asserted`. Each document is read as
  `knowledge.get` serves it: the namespace's own document only where your labels let you read it, else, for a document
  the namespace holds only in a mirror of one of its sources, only a copy your access list admits now. An entry in a
  namespace the caller cannot read, one that names a mirror, a derived copy or a code store itself, a document your
  labels or your list do not let you read, or a document that is gone or holds no turns states nothing and is not named
  back. Each document whose turns were read is recorded among the run's reads. The decision's fields pass the blacklist
  before the model is sent them. A person in their own session needs none: their fields are `reviewed`.
- **Evidence that cannot be checked**: when the turns cannot be read, whether you may read a namespace or a mirrored
  copy cannot be checked, or the model fails, times out or answers nothing readable, the fields are stored `asserted`,
  the answer's `degraded` holds `decision_evidence: unread` and `next` says to send `evidence` again. When model calls
  are switched off, for the org or for the whole deployment (`LOOM_LLM_PROVIDER=none`), no turn is read and `next` says
  so instead.
- **Bases are the server's**: a body that sends `decision_maker_basis`, `owner_basis` or `due_basis` is served, the
  key is named in `ignored_args`, and nothing of it is stored.
- **During an upgrade**: a server of an earlier release stores none of `owner`, `due` and `evidence` and names them in
  `ignored_args`, and the SDKs raise their not-applied error for them. While a live server runs a build that would
  drop the people fields from a record or leave them out of a person's erasure, this release refuses a call that sends
  any of the three with 503 `OVERLOADED`, reason `rollout_incomplete`, retry in 30 seconds, and writes nothing; a call
  that sends none stores no basis, and its decision maker reads as `self` when it is the calling agent.

### Where a decision came from

Every read that serves a decision row says where the decision came from in `origin`: `memory.get`, `memory.get_by_id`,
`memory.list`, `memory.search`, `memory.for_file`, `memory.related`, `memory.timeline`, `memory.stack`,
`memory.inspect`, `memory.evidence`, `conflicts.list`, `namespace.worklist`, the `use_guidance` entries of
`context.pack`, each decision `decision.precedents` and `run.get` serve, `memory.chain`'s `seed_decision`, the decisions
of the runs `code.why` and `code.review_brief` list, and the precedents `question.ask` finds (a poll serves the stored
references, without them). A read that serves rows of every type answers these fields on its decision rows only. A read
that takes them from the decision's head, as `memory.related` and `memory.timeline` do and `memory.search`,
`context.pack` and `conflicts.list` do for a row read without them, reads that head under the caller's label scope, at
the name the row is stored under. A decision stored in its namespace's derived shadow takes the origin, quote, check
flags and people of its namespace's key, where its sources and record are kept, and folds only the review records made
on the version it is served or on another version of its row the caller's labels let them read, never by the text a
record names: a review of a person's kept version folds for a reader of that version, not for every reader of the
revision they share from it, which keeps its text. A share or a relabel writes that revision with the kept version's
attestation columns, though, and every reader of the revision folds those columns as a confirmation that names the kept
version's confirmer. On such a decision a review record that names no version folds for no reader. The `verified_by` and
`verified_at` a review writes, which every reader of the revision is served, are projected from the records made on the
revision's own row at its label set alone, on versions that carry no removal entry the revision does not, so no later
review writes the kept version's confirmer there, and a review that changes what those records project replaces the
columns a share carried. The `confirmation` `decision.review` answers is folded the same way, and a person whose earlier
confirm folds for no reader, or only on their own kept version, has their next one recorded, by `decision.review`,
`memory.verify` or `stewardship.review`, rather than taken as a repeat. That holds where the attestation columns still
name them too: the confirmation readers fold from those columns stands on no record their read holds, at most a confirm
or an upgrade record stored on a version they do not read, so it is no repeat, and their withdraw takes back the record
behind it. A revoke, or a steward's correction request or request for evidence, clears only a confirmation the caller's
reads fold, and the record limit (422 `review_history_full`) counts only the records the caller reads, except for a
withdraw that would reopen the decision. Past the limit among every record of the decision, a review and the background
leg write from the records every reader of the revision reads, and neither reopens the decision or moves its sources
back to live, since a mark the caller cannot read may hold it rejected: a withdraw that would reopen it there is refused
422 `review_history_full`. Its status there moves only towards `rejected`: a mark taken there is final, since its
maker's withdraw would reopen the decision, and the leg can reject the decision over a mark among those records whose
withdraw is not among them (made on a version under another label set or carrying a removal entry the revision does not,
on another row key, or by an older build). A withdraw that folds for no reader (one an older build recorded, or one made
on a version the caller no longer reads) leaves the confirmation or mark it took back standing in their reads, a mark on
a decision that withdraw reopened included: its maker is offered the withdraw again, and it takes back that record. A
mark that folds for no reader still leaves the decision `rejected`, since the mark wrote its status: the decision reads
`rejected` with no `marked_wrong`, and no withdraw reopens it: its marker's finds no mark of theirs, and a namespace
admin's takes back no mark the admin cannot read. When a decision's head has since moved to a label set the caller does
not read, `memory.related` and `memory.timeline` serve it without them, and a fresh search, `context.pack`'s included,
leaves out a fact or anchor hit whose head it cannot read, as one whose head is gone. A passage hit is still served with
its `origin` and people fields, and its `confirmation` reads `unconfirmed`, since the confirmation is folded from the
head.

| `origin`   | The decision                                                                                  |
| ---------- | --------------------------------------------------------------------------------------------- |
| `meeting`  | was mined from a meeting transcript                                                           |
| `chat`     | was mined from a Slack thread or a channel's day                                              |
| `email`    | was mined from an email thread, once every live server keeps one record per mined decision    |
| `issue`    | was mined from an issue thread, once every live server keeps one record per mined decision    |
| `document` | was mined from any other document, or read from a merged pull request's description           |
| `recorded` | was recorded through `decision.record` by an agent or a person, or written under another name |

A mined decision is a row of the extractor's identity (agent `loom-decisions`, user and session `-`). Its origin
comes from its [lineage edge](../architecture/decision-lineage.md). For a row with no edge yet (one an older build
mined), a read takes it from the document the row's `source_resource_id` cites, which is what the edge the
`decision_cascade` worker writes will say. Some reads skip that second read and serve such a row without `origin`:

- reads with a time bound: `memory.search` hits, within the bound of the search's other reads, and `conflicts.list`,
  within 40 ms;
- reads whose rows carry no citation: `namespace.worklist`, `memory.inspect`, and `memory.list` ordered by score.

A decision record whose writer's row is gone, as `run.get` can serve one, takes the origin its key's edges name, else
`document`. A read whose edge or document read fails serves the row without the fields it could not work out and
names `decision_trust` in `degraded`.

`check_flags` lists the words of a meeting decision to check against its recording ([check flags](#check-flags)).

`memory.get` and `memory.get_by_id` also answer `quote`, `source_gone` and `rederiving` for a decision, and leave them
out for a row that is no decision. Each decision `decision.precedents` and `run.get` serve, `memory.chain`'s `seed_decision`, and each
decision of a run `code.why` and `code.review_brief` list, answers `quote`, and names its live row's `memory_id`,
`content_sha256` and `version`, which `memory.get_by_id` takes with no other read (empty and 0 when the row was not
read).

- **`quote`**: the decision's outcome quote, the first quote of the source that speaks for it, with the turn it was said
  in. That source is never one that supports a proposal waiting for review; a source that supports the decision's
  current version comes first, so the quote states the text served; then a live source before a kept one, a source that
  holds a quote before one that holds none (such as a folded one or one whose quotes an erasure emptied), and the newest
  said. The quote block holds `speaker`, `said_at`, `turn_id`, `offset_start_ms` and `offset_end_ms`, `permalink` for a
  Slack message, and `time_precision` (`turn`; `marker` when the transcript gives a turn's start alone; `section` when
  the quote was not found in a turn). A recorded decision, or a mined one whose edge holds no quote, has none.
- **Said by**: `offset_text` is how far into the recording the turn starts, written for people:
  `12:34 into the recording`, `12:34 into the meeting` at `marker` precision, and empty for a chat quote or one with
  no turn. A meeting that was stopped and started has one recording file per part, and each plays from 0:00, so an
  offset alone would point into the wrong file: `recording_file` is the quoted turn's file (1 for the first, 0 for chat
  or no turn) and `recording_files` the meeting's count (0 when not known), and a turn 5 seconds into the second of two
  files reads `0:05 into recording 2 of 2`. Without the count, as when the document's namespace is one the caller cannot read, it
  reads `0:05 into recording 2`. A quote with no turn in a meeting with one recording file gives the transcript
  section's time span in `section_window` (`10:00–15:00`); it is empty with several files, since a section heading
  counts from the start of the first.
- **Link**: `link` opens the quote's source: the Slack message, or for a meeting its recording, else its transcript,
  and `link_kind` says which (`chat`, `recording` or `transcript`; empty with no link). A recording link opens the recording at its start, not at the turn, so a reader goes to the offset by hand. A
  document in another namespace than the decision's serves its link and file count only to a caller who may read that
  namespace; anyone who may read the decision reads its quote's words. When that grant cannot be read, the link and
  file count are left out and `degraded` names `identity: decision_source_unverified`.
  A quote from a later source than the one the decision's row cites has that document's facts read next; when that read
  fails or the read's time bound is spent, the link and file count are left out and `degraded` names
  `decision_trust: quoted_facts_unread`. A read that serves the review actions judges the caller's part on that later
  source's attendee list, as `decision.review` does, so when that read fails it offers no action and names
  `decision_trust: item_facts_unread`.
- **`source_gone`**: true when the decision's document was removed while a person kept the decision (pinned,
  attested, edited or restored), which the `decision_cascade` worker records as a `kept` edge
  ([the frozen rule](../architecture/decision-lineage.md#the-frozen-rule)).
- **`rederiving`**: true while one of the decision's versions is stated again from its remaining sources, after a
  privacy removal took the document its words came from, and every review action waits until that ends
  (`decision.review` answers 409 `PRECONDITION_FAILED`, reason `rederiving`). When that version is the current one,
  the decision holds no text and `quote` is a remaining source's; otherwise its text and quote are the current
  version's. It ends within 24 hours of the removal: the version is stated again, or purged and the latest said
  version left made current ([re-derivation](../architecture/decision-lineage.md#re-derivation)). Decision rows answer
  it too, left out when false.

A `search.query` memory hit of a mined decision carries the same facts without the quoted words, with the quoted
document's title and the read of that document, and only for a caller who reads the document
([unified search](./unified-search.md#searchquery-over-http-and-the-sdks)).

In the dashboard, the memory drawer shows a decision's origin as a badge ("From a meeting transcript", "From Slack",
"From a document", "Recorded"). Under the value it shows who said the outcome and when: "Said by Ben · 0:05 into
recording 2 of 2 · Nov 3, 2026, 14:20 UTC", or for a quote with no turn "Said between 10:00 and 15:00 into the
recording". A button beside it opens what `link_kind` names: "Open recording", followed by "then go to 0:05 in
recording 2 of 2" since the recording opens at its start, "Open transcript in Drive", or "Open in Slack". A decision whose source is gone
shows "Source gone: the document this decision was mined from was removed. A person stood behind the decision, so it
stays."

A decision is dated by when it was made. The `made_at` that `decision.precedents`, `memory.chain`'s `seed_decision` and
`run.get` serve on each decision is its `valid_at`, else the time it was recorded. A decision mined from a meeting or a
chat has the time its outcome was said as its `valid_at` (**Said time** below), so one mined today from last week's
meeting reads last week. The dashboard shows the date on a run's decisions and on a question's precedents as
"Said Nov 3, 2026" for a meeting or chat decision and "Decided Nov 3, 2026" for any other, with the UTC time on hover.
`memory.search` and `search.query` filter by the same date with `since` and `until`
([a date window](./memory/search-and-ask.md#a-date-window)).

An agent's `context.pack` decision line names where a mined decision's outcome was said, with the labels a meeting's
knowledge line prints: `date=` and `at=` (the UTC day and time of the turn), `speaker=`, `offset=` (as `2/0:05` in the
second of several recording files) and `link=`, each left out when unknown. A line with `date=` prints no other date.

### A decision's history

`memory.history` of a decision key lists the key's memory versions in `rows`, newest first, as it does for any key. Its
first page (no `cursor`) with no `since` or `until` also answers `decision_versions`: every version of the decision,
oldest said first, ingest time breaking a tie. A version said before the current one but mined after it (a meeting
mined after the chat that changed its decision) takes its place by said time and holds no memory version, since it was
never the decision's text.

| Field             | What it holds                                                                                                                                                                       |
| ----------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `version_id`      | The version's record id                                                                                                                                                             |
| `said_at`         | When it was said; null for a record that stores no said time                                                                                                                        |
| `current`         | The version the decision serves now                                                                                                                                                 |
| `superseded`      | A later version replaced it                                                                                                                                                         |
| `statement`       | The version as its memory row states it, a recorded outcome and a proposed stage included; empty where its text is not returned (an expiry anonymized it, or it matches a deletion) |
| `changed_by`      | Who wrote it: the writer of its first memory version; empty for a version mined after a later one, whose record names no writer                                                     |
| `lineage`         | The documents that said it, by said time                                                                                                                                            |
| `memory_versions` | The `rows` versions that hold its text, each as the row's `version_text`, so a caller joins the two lists                                                                           |
| `source_gone`     | A person stood behind the version and its only source was removed                                                                                                                   |
| `rederiving`      | Its remaining sources are stating it again after a privacy removal took its author's document: its `statement` is empty until that ends                                             |

Each `lineage` entry names the document's `origin`, `source_title`, `speaker`, `said_at`, `link` (the chat message, the
recording or the transcript), `offset_ms` (how far from the start of its recording file the quoted turn starts),
`recording_file` (the 1-based recording file `offset_ms` counts from; 0 for chat, an export or a quote not located in a
recording) and `address`, and its `stance`: `states` (it stated the decision's first version), `changes` (it changed
the decision into this version) or `restates` (it said this version again). A source folded past the lineage limit is
left out and counted in the decision's `lineage_folded`. The title, address and link are served only to a caller who
reads the document's namespace; the speaker, said time, offset and recording file are the decision's own copy, served
to anyone who reads the decision. A version a person erasure scrubbed names no speaker.

The versions come under the checks the page's rows passed: they are served only when the page lists the decision's
newest row, so a key whose history lists no version (gone, past its retention window, reached by an unfinished erasure)
or whose writer the caller's history does not read answers none. A decision deleted and recorded again lists only the
versions written since, whatever its earlier life left. A later page answers none, and so does a page of a period
(`since` or `until`): the versions are ordered by said time, which a period of record time does not bound. A server a
release behind answers without `decision_versions`. A decision with a `high` version is audited as its rows are: each
served statement is a `memory.sensitive_read`, on the page's rows or not. `limit` bounds the `rows`, not the versions.
Past a reply budget the oldest `rows` are cut first, then the newest versions, and a first version too long alone is
clipped in its `statement`; `next_cursor` reads on below the last row kept, or reads the rows from the newest when the
cut kept none.

`memory.chain` from a decision the extractor mined follows its lineage links as well as its memory edges: `why` reaches
the decision of another scope it restates or revises and the versions it replaced, `impact` the decisions of other
scopes that restate or revise it. A decision the walk reached is followed on the side it was reached on alone, the seed
on each side asked. Each is a node of its own, at the hop of the node it starts from plus the links from there. A
decision of another namespace names its `namespace`, so one key in two namespaces is two nodes, and serves its live rows
there. A version names its `version_id` and serves the decision's row with that version's outcome as its text; the
current version sits one hop past the decision, with no edge between them, and each older one a hop past the version
that replaces it, so the versions read newest said first, and a decision of one version shows none. A version's outcome
is served only where `memory.history` would serve its statement, and the chain audits no read: a version of a decision
with a `high` version, one whose text a deletion or an erasure refused, or one an expiry anonymized, shows no text and
its sentence quotes none, and a version the history does not list, such as one of a life of the key that a delete ended,
shows neither text nor said time. An edge names the `from_namespace`, `to_namespace`, `from_version` and `to_version` of
its ends, each left out when empty, and its sentence names an end of another namespace `<key> in <namespace>` and a
version `<key> as said <day>`. A decision or version the caller cannot read (a namespace outside what the caller reads,
or a token bounded to one user) is left out with its edge and counted nowhere: `not_shown` counts only the keys the walk
reached over memory edges. The walk shows 200 nodes a direction at most; the lineage nodes on each side take what is
left of 200 once both walks placed theirs, and `cut` says when they stopped there. When the lineage links cannot be
read, the chain serves the walk alone and names `memory.chain: decision_links_unread` in `degraded`.

When the source documents cannot be read, a source serves no title and no recording or transcript link, and the
history names `decision_trust: item_facts_unread` in `degraded`; its address and chat message link stay. When the
namespaces the caller reads cannot be read, no source serves a title, address or link, and the history names
`decision_history: source_reach_unread`. When the versions themselves cannot be read, the page serves its `rows` with
no `decision_versions` and names `decision_history: versions_unread`.

### Check flags

Speech recognition mishears names and numbers more often than other words. When the extractor mines a decision from a
meeting transcript, it marks the words of the decision to check against the recording, by fixed rules and with no
model call. A flag changes no word: the decision's text, its ranking and its state stay as they are, and a person
checks the marked words. Each flag has one `category`:

| `category`  | What it marks                                                                                                                                                                                                                                                   |
| ----------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `number`    | a number with its currency, unit or range, a date, a time, or number words: `18%`, `$1.5bn`, `10 to 15`, `3 May`, `14:30`, `twenty five`                                                                                                                        |
| `name`      | a speaker's or participant's name or one of its words; a capitalised word or run that the namespace's entity graph types as a person, organisation, location or place; a run of two or more capitalised words that does not start a sentence                    |
| `term`      | a term or alias the namespace's glossary defines                                                                                                                                                                                                                |
| `term_near` | a word close in spelling to a glossary term of four or more letters that is neither the term nor an inflection of it (`caching` is the term `cache`); `suggestion` holds the term as the glossary writes it, so `Russia` beside the term `Rusk` suggests `Rusk` |

A generic speaker label such as `Speaker 2` or `Unknown speaker` names nobody, so no flag marks its words or its number.
A decision carries at most 10 flags: numbers first, then names, near terms and terms, each text once per category.
A flag names its `field` (`outcome`, `scenario`, `reasoning`, `alternatives`, or `quote` with its `quote_index`) and
the characters it marks there (`char_start`, `char_end`). `offset_ms` and `said_at` are the time of its quote's turn;
a flag in another field takes the outcome quote's. `recording_file` and `offset_text` say where to listen, as a
quote's do: `0:05 into recording 2 of 2`, or empty when no turn holds the words.

A confirm or an edit of the decision at its current content reviews every flag: each reads `reviewed: true`, the
`decision.review` answer counts them in `check_flags_reviewed`, and `use_guidance` no longer names `check_flags_open`. A
new version of the decision opens them again. A Slack decision has none, since its words were typed, and neither does a
document or a recorded decision. A decision serves the flags on its text of the source that stated that text, else
of the one that speaks for it, and the flags on its quote of the source that speaks for it, whose quote it serves, each
a meeting's alone: a meeting decision restated later in a chat keeps the flags on its outcome, and a chat decision
restated later in a meeting serves that meeting's flags on its quote alone. A meeting decision an older build mined gets
its flags the next time its transcript is mined. When the glossary or the entity graph cannot be read, the run names
`decisions.extract: glossary_unread` or `entity_names_unread` in `degraded` and keeps the flags a stored edge holds; a
new edge, or one the run rewrites for its quotes or section, gets the flags found without those words. A
decision the run leaves as it is, such as a pinned one, is flagged in the words it keeps. A read that serves a `high`
decision without its value serves no flag ([who decided, who owns it](#who-decided-who-owns-it)).

Agent text prints one line for each flagged text that no person reviewed, under the decision's line: the decisions
section and evidence lists of `context.pack`, the hit lines and reader block of `loom_search`, the reader block of
`memory.search` with `render="reader"`, and the `memory.for_file` block. A name and the near term on the same words make
one line:

```text
Check the number 18% at 12:34 into the recording
Check the name Russia at 12:34 into the recording, it may be Rusk
```

A cut of a section or of the whole pack never prints a decision's line without its check lines: it leaves out both.

In the dashboard, a meeting decision's quote marks each flagged text: a quote flag's own characters, and for a flag on
the outcome or another field the first place past the speaker's label where the quote holds the same words. Under it,
the **Check flags** row holds one button per flagged text, as in the Review queue's rows and the memory drawer: "18 ·
number", "Russia · name · may be 'Rusk'", with where to listen ("0:05 into recording 2 of 2"). A button brings the
marked words into view. A reviewed flag reads "checked". **Confirm** on a decision with open flags first asks: "Confirming marks 2 check flags as
checked: 18 · number, Russia · name · may be 'Rusk'. Check them against the quote and the recording first."
`loom review show` prints the same `Check …` lines as agent text, and `loom review list` sums them up as
`check flags: 18(number) Russia(name, may be Rusk)`.

### Reviewing a decision

A person confirms a decision as written with `decision.review` (`action=confirm`, with the `content_sha256` they read),
edits and confirms it (`action=correct`), marks it wrong (`action=reject`), accepts or declines its proposed revision
(`action=accept` or `decline`), or withdraws their own confirmation or mark (`action=withdraw`). A confirm of a decision
mined from a discussion (a meeting, a chat conversation, an email thread or an issue) says the discussion decided it,
not that the person agrees, and also confirms the owner and decision maker it names. A correction is the reviewer's own
version of the outcome, reasoning, alternatives, owner, due date or decision maker under the same key; the category and
scenario stay. A decision marked wrong leaves search, and Loom does not mine it again from the same quote. Every read
serves the decision's `confirmation`
([a decision's review records](./memory/history-and-provenance.md#a-decisions-review-records)).

- A writer of the decision's namespace confirms, corrects, marks wrong, accepts and declines any decision. Marking wrong
  a decision another person confirmed or edited, or a pinned one, needs a namespace admin.
- A person who took part confirms a mined decision with read access: Loom matches the verified emails and verified
  aliases tied to their account (an SSO account's email, or one linked through an invitation,
  [Membership and grants](./namespaces-and-sharing.md#membership-and-grants)) against the emails of the people the
  item recorded, case ignored, and never by display name. The item is the source that speaks for the decision, whose
  origin and quote it serves: a later item that restated it is judged on that item's people. A person whose email is
  not on the list reads which email Loom tried, so one signed in under another address knows to link it. Correcting,
  marking wrong, accepting and declining need write access: the participant sends the decision's link to someone who
  can edit there.
- The person who marked a decision wrong, or a namespace admin, reopens it by withdrawing the mark. A person's edit
  after a mark sets the decision active and leaves the mark standing: its maker is offered `withdraw` there too, which
  takes the mark back and reopens nothing (`reopened: false`), and `caller_review` names it `reject`.
- A service account's confirm is recorded as checked by a process, not as a confirmation, and only a person corrects,
  marks wrong, accepts, declines or withdraws.

**People.** A correction's `fields` take `owner`, `due` and `decision_maker`; `""` clears one, and a field left unset
stays. Each one sent is stored with the basis `reviewed`. An owner or decision maker sent as an email a Loom account
holds verified, or as a person address you can read, is stored with that person's keys, as `decision.record` stores
it, and the row's people tags follow, so the `owner` and `decision_maker` decision filters and the owner-left count
find the new person; other text is stored as a name. The statement and its `content_sha256` change only when the
outcome, reasoning or alternatives do. A correction confirms the decision as written, so a people field it leaves
unchanged whose basis is `field` or `asserted` turns `reviewed` too, and a `stated` or `self` one keeps its basis. A
confirm names the owner, decision maker or due date whose basis is `field` or `asserted` in its record's `fields`, then
restamps their bases as `reviewed` over the record version it read; the names, links, tags and `content_sha256` stay.
A record another write changed meanwhile, such as an erasure's scrub, stays as that write left it, and a confirm made
before every live server keeps the people fields names none. The same person's confirm sent again, where a new
confirm would be offered to them, restamps the fields its record names that are still `field` or `asserted` and answers
`changed: true`. An accept writes the proposed version's `field` and `asserted` people fields as `reviewed`. The
answer's `stored_people` holds the fields as stored, each linked person's address for the caller, and `unlinked` names
those stored as a name alone, linked to no person; its `source_class` names the copied class of the decision's row or of
the record that stores those fields. Wherever the prompt fence runs on the answer, a person a source gave or stored with
no basis is fenced as on every read of the decision; MCP does not serve `decision.review`.
Until every live server runs a build that keeps the people fields, a correction that sends one is refused with 503
`OVERLOADED`, reason `rollout_incomplete`.

**Proposed revisions.** When a later statement changes a decision a person confirmed, the extractor stores the change as
a proposed revision instead of a new version
([versions and their sources](../architecture/decision-lineage.md#versions-and-their-sources)). `memory.get`,
`memory.get_by_id` and each `decision.review_queue` row serve it in `proposed_revision`: its `proposed_revision_id`, the
version it would replace, when it was said, the document that stated it, the quotes it rests on and, in `changes`, each
field it changes with its current and proposed text. `accept`, with the decision's `content_sha256` and the
`proposed_revision_id`, makes it the current version, confirmed as written, said at the statement's time; `decline`,
with the id alone, leaves the decision as it is. A revision of a version that has since changed is `stale`: `accept` is
refused with reason `proposed_revision_stale`, and a change it holds is made by correcting the decision. A decline of a
revision already declined, or an accept of one already accepted sent with the decision's current `content_sha256`,
writes nothing and answers `changed: false`; an accept sent again with the hash it first named answers 409 `CHANGED`, as
a correction's retry does. The proposal keeps when it was decided, and the audit row and an accept's review record keep
who did. An id that names no pending revision answers 409 `no_pending_revision`, and the id with another action 422
`proposed_revision_id`. Until every live server runs a build that keeps decision versions, `accept` and `decline` are
refused with 503 `OVERLOADED`, reason `rollout_incomplete`.

`memory.get` and `memory.get_by_id` of a decision serve `review_actions`, and for each action closed to the caller its
reason in `review_refusals` and its sentence in `review_refusal_text`, which names the item's kind and its source.
`memory.get` also serves its `lineage_folded` when a source was folded past the lineage limit. In the memory drawer the
decision shows **Decision maker**, **Owner** and **Due**, each with its basis as a badge (**From a quote**, **From a
tracker field · not confirmed**, **Not confirmed**, **Confirmed by a person**, **Recorded in the session that made it**)
and each role's definition on hover or focus; a read that could not load them says so in their place. It shows
**Confirm**, with a tooltip saying what a confirm means there, **Edit and confirm…** wherever `review_actions` holds
`correct`, **Mark as wrong…**, and **Withdraw my confirmation** (**Withdraw my mark** where the caller's mark stands on
an active decision, **Reopen** on a decision marked wrong); a closed action shows its sentence, and a participant who
may not edit gets **Copy link to this decision**, its address for someone who can: in the Review queue while it waits
there, else in the memory drawer. **Edit and confirm…** edits the outcome, the reasoning, the alternatives and the
people fields, each with **Clear**; after a save, each person field sent says whether it is linked to a person.
**Confirm** takes the place of **Verify** on every decision that offers review actions, recorded ones included. A
pending proposed revision shows its changes, its quotes, **Accept…** and **Decline…**, from the drawer's one
`memory.get` read. A mined decision with review actions is edited only through **Edit and confirm…**: the drawer's
**Edit**, **Delete** and **Report a problem…** stay off it, and a recorded one keeps them. The drawer's **History**
lists a decision's versions by said time first, each with its sources and the memory versions that hold its text, each
named as its row below is (**Current**, or when it was written) and linked to it, then the memory versions. A history
page that names no decision version (from a server a release behind, or cut to its budget) shows the memory versions
alone. A [repository's trunk](./dashboard.md#a-repositorys-trunk) offers none of these in its drawer.
At the command line, save the decision first and choose one of the actions below.
These examples are alternatives. A confirmation also advances the version.
Read the decision again and save a fresh file before another review.

```bash
loom review show <memory_id> --namespace eng --save d.json
loom review confirm <memory_id> --namespace eng --from d.json --apply
loom review correct <memory_id> --namespace eng --outcome "Keep the in-process cache at 80 MB" --from d.json --apply
loom review correct <memory_id> --namespace eng --owner "Ana Diaz" --due 2026-12-01 --from d.json --apply
loom review reject <memory_id> --namespace eng --reason "Not decided in this meeting" --sha256 <content_sha256> --apply
loom review accept <memory_id> --namespace eng --revision <proposed_revision_id> --from d.json --apply
loom review decline <memory_id> --namespace eng --revision <proposed_revision_id> --apply
loom review withdraw <memory_id> --namespace eng --apply
```

Use `--save` and `--from` together. The file holds the decision ID, namespace and text hash.
It also holds the versions of the memory row and assignment record when the server returns them.
Pass the saved namespace to `--namespace` when you review the decision. For scripts, `--json --save d.json`
prints the full response as JSON and saves just the review fields in `d.json`. Check the exit code before using the file.

A review with both versions catches another person's edit to the owner or due date, even when the
statement reads the same. The editor and the interactive command send both versions too.
An older file checks only the fields it contains.
If Loom reports a change, read the decision again and check the new details. `--sha256` alone checks only the text.

The [op's page](./memory/history-and-provenance.md#reviewing-a-decision-decisionreview) has the rules and every
surface.

### Decisions that wait for review

`decision.review_queue` lists the decisions of a namespace that wait for a reviewer, newest first. Each row names in
`kinds` every one it waits for, whichever `kind` listed it, as `memory.get`'s `review_kinds` does, and in `kind` the
first:

| Kind                | Waits for                                                                                                  |
| ------------------- | ---------------------------------------------------------------------------------------------------------- |
| `proposed_revision` | an accept or a decline of the revision a later statement proposed (`proposed_revision` on the row)         |
| `returned`          | a confirm of a version a narrowing re-derived from the collection's other sources (`returned` on the row)  |
| `unconfirmed`       | a confirm of a decision mined from a meeting, a chat conversation, an email thread, an issue or a document |
| `people_lead`       | a confirm or a correction of an owner or decision maker stored with the basis `field` or `asserted`        |
| `owner_inactive`    | a correction of the owner of an open decision whose owner's account was deactivated or removed             |
| `owner_unadmitted`  | a correction of the owner of a per-item decision whose owner its item's list no longer admits              |

Without `kind` the list holds the first four; `kind` lists one, and `owner_inactive` and `owner_unadmitted` only when
asked, at every date ([reviewing per-item decisions](#reviewing-per-item-decisions)).
A `returned` decision is listed at every date, until a person confirms it: when a source stopped being read by the
whole collection, a version a person stood behind that its items gave its text, and that another source also
supports, was stated again from that source's words, and its kept text moved to a decision of the mirror
([narrowing a source](../architecture/decision-lineage.md#narrowing-a-source)). Its `returned` names the person whose
confirmation stood (`confirmed_by`, '' for a version kept for another reason) and whether that is the caller
(`by_you`); when the memory versions that held the version's text cannot be read, `confirmed_by` is '' and `degraded`
names `decision_trust: confirmer_unread`.
A writer of the namespace, who settles it, is the one shown who left. Below writer, `kind: owner_inactive` answers 403
`writer_required` only on a namespace with no live mirror read through its items; on one with such a mirror it lists
the per-item decisions the caller reviews, none when it holds none, and a reader's `kinds` and `review_kinds` name
`owner_inactive` only on those. A decision stored in the namespace's derived shadow is never listed under
`owner_inactive` or counted in `decision_owner_inactive`, and its row offers neither `correct` nor `accept`:
`decision.review` refuses either 422 `label_too_wide` with `cause: record` and writes nothing, as `memory.update_by_id`
and `memory.restore` refuse a revision of such a row, so it waits for a confirm, a mark or a decline alone. Its
review records count toward its row's filters (`needs_evidence`, `participant_mine`), confirmation, actions, marked view
and `total` only where made on the version it is served or on another version of its row the caller's labels let them
read, as every other read of the decision folds them ([where a decision came from](#where-a-decision-came-from)). A
recorded decision is listed for its people, an owner or decision maker sent with no support (`people_lead`) or an owner
who left, with `origin` `recorded` and no item or quote; proposed revisions belong to mined decisions. A decision waits
for `people_lead` or `returned` only by an active record the caller reads, judged by its own label and by its writer's
memory row, as decision trust serves it: a record whose writer's row took a removal the caller does not hold after the
record was written names neither kind, in the list, `total` or the worklist's count. A mined row holds the quote the
decision was mined from, the turns before and after it, its check flags, its confirmation and the review actions the
caller may take. A viewer reads it. `total` counts the namespace's own decisions over every page, an upper bound since a
page drops the rows its reviews settle, and on a collection the per-item decisions the mirror rows that page read admit,
a floor that can change from page to page. `participant_items` counts the decisions from items the caller took part in,
matched by their verified emails, verified aliases and person keys as for a confirm, those whose owner or decision maker
is linked to the caller (the row's `decision:owner:` or `decision:maker:` tag holds a person key of one of their
verified emails or verified aliases), and those the caller confirmed or corrected and did not withdraw.
`participant_mine`, `origin` (`meeting`, `chat`, `email`, `issue` or `document`, which leaves out the recorded
decisions), `source`, `source_uri` (each of which also leaves out the recorded decisions), `has_check_flags` and
`needs_evidence` narrow the list, and `include_quotes` adds up to five other quotes of each decision.

- **The window.** The list holds the last 30 days (`window_days`) by when each decision was said: an unconfirmed
  decision's item time, a proposed revision's statement, a people lead's version. When the first page is empty and
  names no `next_cursor`, `older_total` counts the older decisions that wait, and `window_days: 0` lists every date.
  An empty page with a `next_cursor` counts none: the next page may still hold rows of the window.
- **One decision or one item.** `memory_key` reads one decision, and `source_uri` the decisions of one meeting,
  conversation, thread or document. Send `window_days: 0` with either to find it at any date.
- **Marked wrong.** `marked_wrong: true` lists the decisions whose mark stands, newest mark first, from every origin:
  every mined source and recorded decisions. The person who marked one, or a namespace admin, is offered `withdraw`,
  which reopens it. Only `origin`, `memory_key`, `include_quotes`, `limit` and `cursor` apply there, and another
  filter answers 422 `reason=filters`. Under the Postgres memory authority the decision's Postgres head decides
  whether it is rejected, so a mark is listed while ClickHouse's copy of the row still holds it active. There `total`
  counts each mark on a decision row the caller reads, whatever that copy's status: an upper bound, since a page
  leaves out a decision whose head is no longer rejected, such as one whose mark was withdrawn. A row whose head took
  a removal the caller does not hold still counts until its revision is published, and no page lists it.

A decision leaves the list once a review settles each kind it waits for, and once an erasure or a removal of its item
reaches it. A row from an item in a namespace the caller cannot read keeps the quote's text, speaker and time, and
leaves out the item's title, its link and the turns around the quote; a proposed revision from such a document leaves
out its title and link. A sensitive decision (`sensitivity` `high`) is listed without its outcome, scenario,
`content_sha256` and check flags, and without the words of its quotes, which usually hold the same words: its quote
keeps the speaker, the time and the link. Its proposed revision names the changed fields with `current` and
`proposed` empty and its quotes without their words. Its row refuses each review that names the hash, `accept`
included, with reason `sensitive`; the decision's read by id, which is audited, serves its text, its hash and those
reviews. A row is served, judged and kept by `origin`, `has_check_flags` and `participant_mine` as the source that
speaks for its decision, which may be a later one than the item that lists it: its origin, its quote, its check flags
and the people a confirm is offered on are that source's, and `total` counts the row by the one that lists it. An item
that only proposes a change to the decision lists it only when no other live source of the decision passes the list's
`origin` and `source_uri` and, when `unconfirmed` is the row's first kind (no pending proposed revision of the list
comes before it), has an item time inside the window or none. A read that could not decide the actions, the read of
that source among them, offers none and names `decision_trust: item_facts_unread` or `roles_unread` in `degraded`.

In the dashboard the Review queue's **Decisions** tab reads this list, with its count
([the Review queue](./dashboard.md#the-review-queue)). **Waiting** and **Marked wrong** switch the view, **All**,
**Meetings**, **Chat**, **Email**, **Issues** and **Documents** the origin, and the chips the filters; **Include older
than 30 days** lifts the window. **All** sends no `origin`, so it lists every row of the default view: decisions of
every origin, recorded ones included, and each kind but `owner_inactive` and `owner_unadmitted`. Each row shows what
it waits for: a proposed revision's changes (Field, Current, Proposed) with **Accept…** and **Decline…**, a returned
decision's line on whose kept version was re-derived, a people lead's **Owner not confirmed** or **Decision maker not
confirmed**, and a decision whose owner left **Owner left:** and the owner's name, with **Edit and confirm…** opening
on Owner. Above the list, while the Review queue's count says a person left with open decisions they own, each such
person is one line from `namespace.worklist`'s
`decision_owner_inactive` entries (20 at most, then how many more), and **Show decisions whose owner left** sets the
filter (`kind=owner_inactive` in the address), shown as the removable chip **Owner left**. The tab counts
`discussion_decision`, `decision_owner_inactive`, `decision_orphaned` and `decision_owner_unadmitted`, each once. The
tab offers confirm, correct, mark wrong and withdraw on each row, and names an item whose title the caller cannot read
by what it is: a meeting, a conversation, an email thread, an issue or a document. A sensitive decision's revision
names its changed fields alone, with the served sentence in place of **Accept…** and **Decline…**: its drawer reads
and accepts it. A proposed revision is also accepted or declined with `loom review accept` and `loom review decline`.
While a decision waits, the memory drawer's confirmation label and **Copy link to this decision** open the tab on that
decision (`/admin/review_queue?tab=meetings_chat&key=<memory_key>`, with `kind=owner_inactive` when its owner's
departure is all it waits for), whose row offers **Show all from** its item, the decisions of that item at every date
(`source_uri` in the address). A decision the list leaves out keeps a plain label, and its Copy link opens it in the
memory drawer. A sensitive decision's row shows **Sensitive: open it to read**, which opens it in the memory drawer.
From the command line, which lists every kind and origin
([without the dashboard](../guides/without-the-dashboard.md#list-the-decisions-that-wait-for-review)):

```bash
loom review list --namespace eng --mine
loom review list --namespace eng --kind proposed_revision
loom review list --namespace eng --kind owner_inactive
loom review list --namespace eng --key decision:redis --all-dates
loom review list --namespace eng --marked-wrong
```

### Per-item decisions and orphaned decisions

A decision mined from a source whose items each have their own access list (a mirrored or observed source) is a per-item
decision: only the people the list of the item it governs from admits read it. A read of the collection serves it with
`access: per_item` and the collection's name, and answers a caller the list does not admit as for a decision that does
not exist: `memory.get` by key, `memory.get_by_id`, `memory.history`, `memory.timeline`, the `decided_in` links of
`knowledge.get`, `decision.precedents`, `search.query` and, with `include_per_item: true` and a `mirror_cursor`,
`memory.list`. A recency list of the present folds them in newest first beside the collection's own rows: it first
reads twice its `limit` of them (1,000 at most) a page, from `mirror_cursor` (`""` on a first page, then the
`next_mirror_cursor` of the page before, which reads back only for you and the same filters); a page whose read of them
came back full and holds one you are admitted to stops before the collection's rows older than the last one read, so it
can hold fewer entries than `limit` with `truncated` true. A page whose read holds none you are admitted to reads on, up
to 1,000 a page; a decision you are admitted to behind more than 1,000 you are not comes on a later page after older
collection rows, or not at all once the collection's rows end first, and a narrower filter reaches it. A list that
sends `include_per_item: true` with no `mirror_cursor` folds none in, and names `mirror_cursor` in `applied` (reason
`per_item_not_folded`) in a collection with per-item sources. A list without `include_per_item` leaves them out and
counts in `applied` those of the same first read that you are admitted to. `memory.timeline` merges in the admitted
decisions among the first twice its `top_k` of them in its order (1,000 at most), and never leaves out a collection
event for them, so an admitted decision past that read is not served; a narrower `since` or `until` reaches it. A
`decided_in` link names such a decision at the collection's address, `decision:<collection>/<key>`. The dashboard's
memory drawer of such a decision shows **Visible to the item's list only**.

A per-item decision is orphaned once no item of its list is left to govern it, since the item it came from is no
longer listed: no list admits anyone, so it is served to nobody. A collection's admins see one `decision_orphaned`
entry in `namespace.worklist` with the count of them in `open_count` (a floor past 10,000, with `state` `capped`),
naming no decision, and in the Review queue's **Decisions** tab a line with **Delete…**. A decision whose item is
listed again is served again and leaves the count.

`decision.purge_orphaned` deletes them, after a dry run. A call without `preview_sha256` counts the collection's
orphaned decisions, at most the first 10,000 by memory id (`capped` past it), and answers the hash of that set,
deleting nothing. A call with that hash hands the set to the decision cascade: each decision's lineage edges are
marked, their quotes emptied at once, and the cascade's next pass deletes every version and copy of each one across
its passes, so `queued` says how many it took; one whose lineage changed since the read stays for the next call. A
set that changed since the dry run is refused 409 `PRECONDITION_FAILED` with reason `preview_changed`, and on a
deployment where no decision cascade runs (`decision_cascade_enabled` off, or under Loom Lite no background workers)
every call, the dry run first, is refused with reason `cascade_off`.

```bash
loom review purge-orphaned --namespace eng
loom review purge-orphaned --namespace eng --sha256 <preview_sha256> --apply
```

### Reviewing per-item decisions

A per-item decision is reviewed only by people the list of its item admits. A caller the list does not admit gets the
answer for a missing decision from `decision.review` and never sees the decision in `decision.review_queue`, whatever
their role on the collection. A caller the list admits reviews it when they hold writer on the collection (an admin
among them), or when they took part in the item the decision governs from (its record's `origin_item`), by their
verified emails, verified aliases and person keys against that item's recorded participants. Every surface judges this
on that one item, though a later version may quote another item of the same list. `decision.review` names which one let
them in `review_rule` (`writer` or `participant`), and the review's audit row records it. That row, filed under the
collection, is listed only to a caller the item's list admits, as the decision is. A queue row of a per-item decision
carries `access: per_item` and the collection as its `namespace`. As `memory.get` serves the decision, the row's quotes,
check flags and item title, link and address come only from the item the decision governs from, and a pending revision
stated in another item shows only its origin, its quotes' times and the fields it changes.

- **No reviewer.** When the list admits none of the collection's writers and no one who took part in the item and
  reads the collection, the decision has no reviewer: a person with no access to the collection can't reach the
  decision, whatever the item's list says. The people the list admits still read it, with every review action refused
  for the reason `no_reviewer`. No default view and no count holds it, and `memory_key` still reads it. A collection
  admin reads how many wait in `no_reviewer_count` on the first page of a list that names no `kind`, `memory_key` or
  `source_uri`, counted at every date whatever the list's other filters, and never which ones. The count covers the
  newest 1,000 private decisions; past them `no_reviewer_capped` is true and the count is a floor. The state ends when
  the list admits a writer or someone who took part and reads the collection, or when an admin who can read the item
  reviews it. Only an item the check can judge has this state: one from a source read under a shared credential, or
  under a crawl credential whose approval still holds, with a current listing. An item that cannot be judged claims
  neither a reviewer nor the lack of one, and so does an item with a participant known only by a person key (a chat
  handle with no email), a person whose identity could not be read, a read that failed, or a collection whose writers
  cannot all be named.
- **An owner who can't read the decision.** A per-item decision's owner names a person, with their person keys, only
  while the item's list admits that person. A write that sets the owner stores any other owner as a name alone, so no
  people tag, filter or address reaches the person; a write of another field, such as a correction of the outcome,
  keeps the stored owner as it is. A read serves an owner the list no longer admits as a name alone: the `owner`
  filter of `memory.list` and `decision.precedents`, and the queue's `participant_mine`, do not find the decision
  through that owner. An owner who took part in the item is checked through the email the item recorded for them, when
  the account that holds it reads the collection. Any other owner is checked only when every reader of the collection
  can be named, so on a collection open to everyone, granted to a group of groups or read by more people than the
  check takes, such an owner is stored as a name alone. The decision's `tags` still hold the people tag an earlier
  write stored, a keyed person key that names no address.
  Such decisions wait under `kind: owner_unadmitted` for a reviewer to set a new owner with `correct`, page after page
  until every one is listed, and their reviewers see one `decision_owner_unadmitted` entry in `namespace.worklist`
  that counts them in `open_count` and names no person or decision. The entry counts among the newest 1,000 open
  per-item decisions; past that its `state` is `capped` and its count a floor. A decision whose owner left is listed
  under `owner_inactive` instead, unless it is `high`: `owner_inactive` names no `high` decision, and this kind judges
  the owner of one by the item's list whether or not the owner left. An owner whose item cannot be judged is served as a
  name alone and is not listed, and so is an owner a write stored as a name alone, which names no person a read can
  check: a reviewer sets an owner for such a decision with `correct`, as for any owner who names no person. Nothing is
  written when a list changes: the list as it stands at each read decides.
- **Text drawn from documents.** A correction, note or reason for a per-item decision is checked against the
  reviewer's reads of restricted documents. Reads of the decision's own item alone pass, and the decision changes in
  place, for the people its item's list admits. Text drawn from any other restricted document is refused 422
  `derived_from_mirror`, writing nothing, even when that document's list admits every reader of the decision today:
  the decision keeps no record of the other document, so a later change to its list could not be applied. The
  refusal's `items` names at most `write_label_max_items` of those documents, and `items_total` counts them, only to a
  caller every one of their lists admits.

Open **Waiting** in the Review queue's **Decisions** tab. Select **Show decisions whose owner lost access** to see the affected
decisions (`kind=owner_unadmitted`). Remove the **Owner lost access** filter to return to the full queue.
Each row names the owner who lost access. **Edit and confirm…** opens the Owner field.
The editor and the interactive `loom review correct` command read the active decision by ID.
If the decision changed or you lost access to its source, reload it before trying again.
The editor sends only the fields you change. Previewing a correction leaves the stored decision untouched.

A private decision with no eligible reviewer stays out of the default queue. Readers who open it by key see
**No eligible reviewer**. On the first **Waiting** page, namespace admins see a count across all dates and sources.
Changing the date or origin filter does not narrow that count. A list for one kind, decision key or source item omits it.
The count reveals no content. Check that a namespace writer, admin or verified participant in the discussion can read
both the source item and the namespace. If the list was incomplete, **Retry checks** reads every loaded page again.
If only the count or owner lookup failed, the list stays open. **Load more** can find decisions after an empty page.
When Loom cannot match a person to their account, the personal list may miss decisions. Try **Retry checks**
or run `loom review list --mine` again. A decision with too many review records stays out of the list even
after a retry. The dashboard and command report this limit separately.

`loom review list` shows the same counts. With `--key`, `--source-uri` or `--source` it omits unrelated ownership
tasks. To list private decisions whose owner lost access, run

```bash
loom review list --namespace eng --kind owner_unadmitted
```

### Unconfirmed decisions are leads

A meeting, chat, email or issue decision that no person confirmed at its current content is a lead to
check, not a decision to follow. Every text an agent reads prints it with a label before
its text: each `context.pack` section that lists memories (decisions, memories, the
startup recall, the memory stack and other namespaces' pins) and its evidence,
`loom_search`'s hit lines, `loom memory-search` on the command line, `memory.for_file`'s
lines (what the coding plugins' pre-edit recall prints) and the passages `memory.ask`
reads.

```text
- [eng/store by=worker:knowledge-source-sync date=2026-11-03 speaker=Ana%20Ruiz at=14:20Z offset=2/0:05 link=https://zoom.us/rec/share/x] (unconfirmed meeting) pick a store → decided: ClickHouse
```

- **The label.** `(unconfirmed meeting)`, `(unconfirmed chat)`, `(unconfirmed email)` or
  `(unconfirmed issue)`, after `undecided` on a proposal
  (`(undecided, unconfirmed meeting)`) and before a scope
  (`(unconfirmed chat, this session only)`). An out-of-date, contradicted or
  upstream-changed label takes its place, as it does an undecided one. A confirmed or
  corrected decision, and a recorded or document decision, prints none. A document
  decision no person confirmed carries the reason `discussion_unconfirmed` in its
  `use_guidance`, and `[use: …]` on a `loom_search` line, with no label. A decision
  takes the origin of the source that speaks for it, so a meeting decision restated
  later in a document prints none.
- **Source gone.** A decision a person kept after its document was removed carries the
  bracket label `source_gone=true`: its quote can no longer be checked.
- **The legend.** A block that prints one of these labels opens with one sentence on each,
  before the parts on `speaker=`, `at=` and `offset=`, which stay last: "unconfirmed
  meeting, chat, email or issue: mined from a discussion and confirmed by no person, so
  treat it as a lead and cite the speaker and time" and "source_gone=true: the document it
  was mined from was removed, so its quote can no longer be checked". A reply prints each
  part once, and the prompt-recall hook keeps a part only while a line it kept carries the
  label.

`use_guidance` says the same in fields. `memory.get` and `memory.get_by_id` serve it on a
decision (when `fields` is unset or names it), and each `decision.review_queue` row
carries it, as search hits, `memory.stack` entries and `memory.for_file` rows do. Every
read decides it with the decision's trust fields. Its `reasons` gain four values, listed
after the rule's own reason; a `memory.get` or `memory.get_by_id` decides
`people_unconfirmed` only when it serves the people fields or a field of the review
(`review_actions`, `review_refusals`, `review_refusal_text`, `caller_participant`,
`caller_review`, `review_kinds`, `proposed_revision`) and never for a `high` decision it
serves without its value, so a `memory.get` whose `fields` name `use_guidance` and none
of those leaves it out:

| Reason                   | When                                                                                         | `next_step`                                                                                                               |
| ------------------------ | -------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `discussion_unconfirmed` | a decision mined from a source that no person confirmed                                      | as the other rules decide; `validate_lead` under `no_attestation`                                                         |
| `people_unconfirmed`     | an owner or decision maker known from a source's field or as sent, which no person confirmed | as the other rules decide                                                                                                 |
| `check_flags_open`       | a check flag that no confirm or edit reviewed                                                | as the other rules decide                                                                                                 |
| `source_removed`         | its document was removed while a person kept it, so there is no source to check it again     | as the other rules decide: `follow_if_applicable` under `human_review_current`, `validate_lead` without a person's review |

A decision with `source_removed` never reads `source_recheck_needed`; a changed code link
or a closed PR still asks for a recheck. A single-row read decides the guidance in the
same round as the decision's trust fields, each of its three reads (the code links, the
cited source, the closing event) cut at 50 ms, and with the upstream state its own
`upstream_changes` read: a decision whose `depends_on` upstream changed reads
`upstream_recheck_needed`, as its search hit does. The queue reads the three once per
page, within what is left of the request's budget and at most 0.2 s, and reads no upstream
change: `memory.get` on the decision lists them. Neither reads a dispute. A code or source
read past its bound, or a source read that fails, leaves its part `unknown` and names
`guidance_unread` in `degraded`. A code read that fails reads `unknown` and names
`use_guidance: code_state_unknown`, and an event read past its bound or failing reads no
event and names `use_guidance: event_state_unknown`.

The descriptions of `loom_search`, `context.pack` and `decision.precedents` tell an agent
to present these decisions as leads, cite the speaker and time, and suggest the person
confirm each one in Loom, from the decision itself (its Unconfirmed label) or with
`loom review show <memory_id>`. An agent that calls `decision.review` through `loom_op`
reads that only a person reviews a decision, and the same two places.

### Decisions that rest on assumptions

A decision made under an assumption names it in `depends_on`; what led to the decision goes
in `caused_by` or `influenced_by`. The difference is what a later change does: a change to a
`depends_on` key raises an upstream note on the decision, so every read that serves the
decision says the assumption it rests on changed, and a change to a `caused_by` or
`influenced_by` key raises none. Name in `depends_on` only the facts that must stay true for
the decision to hold.

```python
await agent.memory.set("vendor/limits/queue", "The queue vendor caps a message at 256 KB.")
rec = await agent.decision.record(
    category="architecture",
    scenario="payload transport for export jobs",
    reasoning="Export payloads stay under 200 KB, inside the vendor's message cap.",
    outcome="send export payloads inline on the queue",
    depends_on=["vendor/limits/queue"],
)
```

When `vendor/limits/queue` is revised, reads of the decision carry the change in
`upstream_changes`, with the text it rested on, who changed it and `keep_call`, and
`namespace.worklist` lists it under `upstream_changed`. Whoever reads the note checks the
decision against the new text: while it still holds, the entry's `keep_call` settles the
note; when it does not, a new `decision.record` revises the decision, which settles its
notes too. In the dashboard, the Review queue's
[Upstream changes](dashboard.md#upstream-changes) tab lists every decision waiting on such a
check, grouped by the assumption that changed
([when what a fact rests on changes](../concepts/memory.md#when-what-a-fact-rests-on-changes)).

### Recorded requirements, hypotheses and experiments

`requirement.record` keeps a requirement the team holds: what is required, why, where it
comes from and when it does not apply. `hypothesis.record` keeps a claim the team expects to
test and what would show it wrong. `experiment.record` keeps what was tried, under which
conditions, its result and the hypotheses it tests. Each writes a searchable row, typed
`requirement`, `hypothesis` or `experiment`, and a record of its fields; the key is the one
sent, or `req:`, `hyp:` or `exp:` and the name's words (`warm cache` is `hyp:warm-cache`).
Recording the same key again revises the writer's own row and record. Each writer of a key
keeps its own record, and its fields never mix with another writer's; under the
`newest_wins` policy the newer writer's row retires the older one. The three ops are
experimental.

```python
await agent.call(
    "requirement.record",
    name="export payload cap",
    statement="An export payload stays under 200 KB",
    source="the queue vendor's contract",
    depends_on=["vendor/limits/queue"],
)
await agent.call(
    "hypothesis.record",
    name="warm cache",
    claim="Warming the cache before a deploy halves the first-minute latency",
    refutation_criterion="the first-minute p50 stays within 5% of a cold deploy",
)
await agent.call(
    "experiment.record",
    name="warm cache staging run",
    tried="Deployed to staging twice, once with the cache warmed",
    conditions="staging, 2,000 rps replayed traffic",
    result="the first-minute p50 fell 8%, not half",
    status="done",
    tests=[{"key": "hyp:warm-cache", "outcome": "refutes"}],
    evidence_refs=["run 4127"],
)
```

A recorded requirement is not a run's requirement. A run's `requirements`
([runs](runs.md#change-summary-and-requirements)) are what one run must achieve, each
covered once a check naming it passes, and they leave with the run. A recorded requirement
outlives every run. Its `depends_on` keys are watched as a decision's are, so a change to one
lists it in `upstream_changes` on the requirement. Its `derived_from` keys name where it came
from and are watched the same way, and rows that rest on the requirement are told when it
changes.

A hypothesis reads `open` until something assesses it. Its writer states `open`,
`supported` or `refuted` with `status`, and the `supports`, `validates` or `refutes` links
into the key from experiment rows that are done assess it too. The status a read serves in
`kind_state` is the latest of these assessments: `status_by` is `writer` for a stated
status, or the experiment's key. A link dates its assessment by when it was first
written: the same live link written again with `memory.link` keeps that time, so it
assesses nothing anew. An experiment assesses a hypothesis row only when every
reader of that row can read the experiment, so a team experiment never sets a user's or a
session's hypothesis. Every write that changes the evidence sets the status again: an
`experiment.record`, a `memory.link` that writes or removes a `supports`, `validates`,
`refutes` or `tests` link, a delete, clear, retirement, restore, retype, move or copy of
an experiment row, a hypothesis row written where its writer held no live one, copied,
restored or rolled back, and the erasure of an experiment's writer. A link's answer names
what it set in `status_set`; while not every replica keeps hypothesis status yet, the link
is written and answers `status_deferred: true`, and the next evidence write sets it. Each
recompute sets every hypothesis row at the key, so another writer's record or experiment
can change this writer's status. It reads at most 100 rows a key, by agent, user and
session: the recording writer's own row is always among them, and a row past them keeps the
status it holds. A record's `status_set` names each status its recompute wrote; a
concurrent write at the key can set another before the record answers, and `kind_state`
reads the writer's row as it is then. A record without `status` over an assessed row
recomputes nothing, and the record keeps the writer's stated status through it and through
a `memory.record.write` under the `hypothesis` schema, which refuses `stated_status`,
`stated_at` and `stated_by`.

An experiment's `tests` names each hypothesis once with its outcome: `supports` and
`refutes` write that link, and `inconclusive` writes a `tests` link, which assesses
nothing. Each tested key the caller cannot read, or with no live row, is listed in
`tests_missing` with no link; the record keeps the whole list as sent. A changed outcome
removes the caller's own row of the experiment's other evidence link to that hypothesis,
in the same insert as its new link. Each author holds its own row of a link, as each
writer holds its own record: another author's row of the old outcome stays, and the
hypothesis reads the latest assessment. The author is the calling token's subject, so the
writers under one subject (an agent's sessions, the users one service token writes for,
every writer with auth off) share one row of a link. A hypothesis the call leaves out
keeps its links. An outcome recorded again with the same result writes nothing, unless
the caller also holds a row of another evidence link to that hypothesis, such as one it
linked with `memory.link`: that row is removed and counted in `edges_written`. A `done`
experiment recorded again with a new `result` or `evidence_refs` ran again, so each
outcome it names is a new assessment, dated now. Each link the record writes names in its
`evidence`, beside `experiment.record`, the record's `assessment_id` after `assessed:`.
The server sets that opaque id and keeps it while the writer's `result` and
`evidence_refs` stay the same, so a link holds no text of the result. While they stay the
same, whether an outcome is new is read from the record holding the id that the caller's
own row of the link names, or the link's newest row when the caller holds none, whichever
writer or key wrote that record: another writer's record of the same result, or one at
the key `memory.move` gave the experiment, is no new assessment, and the same call sent
again after its links failed to land still writes them. When only other authors' rows
hold such a link, the record writes the caller's own row of it, dated as the link was
declared, so the caller's outcome stays when those authors remove theirs. A link whose
record was erased or lies outside the caller's read scope is written again, so the answer
tells nothing of a record the caller cannot read.
`memory.record.write` under the `experiment` schema refuses `assessment_id`. A `planned`
experiment takes only `inconclusive`, and is refused over a live `supports`, `validates`
or `refutes` link of its own (422 `planned_has_outcome`): remove that link first with
`memory.link(tombstone=true)`, which removes the caller's row of it while `other_authors`
counts the authors whose rows still hold it, or record the experiment `done`.
`memory.link` refuses the same outcome links from an experiment whose rows the caller can
read are all `planned`; a link from one it cannot read is written and assesses nothing
until the experiment is done.

A row that rests on a hypothesis through `depends_on` or `derived_from` hears when the
hypothesis is refuted: `upstream_changes` lists a `refuted` change whose `cause` names the
experiment's key, or `writer` for a status its writer stated. A row resting on a
requirement, hypothesis, experiment or decision that was set aside lists a `set_aside`
change with the reason and note. Setting the resting row aside settles its notes, unless it
is already set aside or refuted, and its own dependents then hear of it, one link at a time.
A resting hypothesis's own refutation settles its notes too. A row set aside with reason
`premise` and the upstream's key as its note lists a `reinstated` change once that upstream
is no longer refuted or set aside
([upstream notes](../concepts/memory.md#when-what-a-fact-rests-on-changes)).
[Development knowledge](../use-cases/development-knowledge.md) follows a refuted hypothesis from its record to the
settled note on a decision that rested on it.

### Extract decisions from a document

`loom decisions extract` reads one [knowledge](knowledge.md) document and records the decisions it states. It runs
in-process with no token, so it is an operator command, and it calls the configured LLM per window of the
document's sections: a read (twice for a window read again, below) and a support check, plus one more check per window
when a stored decision looks gone, also in a dry run. Its model calls are not gated by the
namespace's cost cap. A model call held for the org (its model calls switched off, or refused or deferred by the
inference gateway), for a model read or for an embedding a write needs, stops the run: nothing more is written,
nothing is retired, and it exits 1. The document-source sync runs the same extraction on each document it writes,
within a share of the namespace's cost cap ([mining decisions](knowledge.md#mining-decisions)). A copy of a Slack
channel whose members were not told that a model reads it is refused, a dry run too, and exits 1
([turning mining on](../guides/slack-channels.md#turning-mining-on)).

```bash
loom decisions extract --org O --namespace NS --source-uri URI            # dry run: prints what it would write
loom decisions extract --org O --namespace NS --source-uri URI --apply    # writes
loom decisions extract --org O --namespace NS --source-uri URI --repo OWNER/NAME --into source --apply
```

- **Repository**: by default the document's namespace is where its code names are looked up and its decisions are
  written, which fits a document added to a repository's code namespace. A document in a person's or a team's
  namespace names the repository with `--repo OWNER/NAME` (or a remote URL,
  [read without its user info](code-index/repositories.md#how-loom-reads-a-repository-reference)), matched by owner/name as `code.repos`
  matches a checkout's remote (a fork's remote is not followed to its upstream: name the upstream); its names are
  then looked up in that repository's trunk code namespace, and `--into` chooses where the rows go:
  - `--into source` (the default for a document outside a code namespace): the document's namespace, each row tagged
    `repo:<id>`, the tag the coding plugins send to `memory.for_file`, so a session whose own namespace (the plugin's
    `namespace`) is the document's gets the row before editing a file it names. The pre-edit hook reads only that
    namespace and the repository's trunk, so a team's shared document whose readers work from their own namespaces
    goes in with `--into repo`. A document in the trunk itself gets untagged rows, read there by every editor.
  - `--into repo` (the default for a document in a code namespace): the repository's trunk code namespace, where every
    reader of the repository gets the row before an edit. `source_resource_id` still cites the document in its own
    namespace. A document outside the trunk is mined there only when every reader of the trunk reads its namespace
    anyway (**Labels** below): a namespace of the trunk's default label, one granted to the public, or one everyone in
    the org reads (granted to everyone, or an org-readable code namespace). The rows are the trunk's: erasing the
    document's namespace leaves them, and `memory.delete` in the trunk removes them.
  - **Tags**: under `--into source` for a document outside the trunk, a row of the extractor's that the run keeps as it
    is (pinned, attested or with a recorded outcome, still stated or not judged, or one the retire step keeps because it
    is still stated or was not judged), and a row it tags `source-changed`, gains the `repo:<id>` tag by a tags-only
    write; another writer's row gains none.
  - **Access**: the run reads the document's namespace and the repository's, and writes where the rows go. With an
    auth context bound it checks each (viewer, viewer, and writer, or viewer for a dry run) and refuses before any
    model call; the CLI runs with none, as the operator.
  - **Rows from an earlier run**: every memory row the reconcile and retire steps read is in the namespace the rows go
    to, so the run refuses before any model call when this document's rows are in another namespace a run may write
    them to (the document's namespace, the named repository's trunk, or, for a document in a branch's code namespace,
    its repository's trunk), or carry another repository's `repo:<id>` tag (any, for a run without `--repo` or with a
    repository that has no remote): going on would leave the document's decisions in two places, or linked to the
    wrong repository. The refusal names a linked repository by `owner/name` when the caller may read it, and a caller
    who cannot read that other namespace is refused. Two cases the run does not see: rows an `--into repo` run wrote
    to a repository other than the one whose code namespace holds the document (any repository, for a document
    outside a code namespace), when a later run drops `--repo` or names another repository, so pass the same `--repo`
    again; and two runs on one document at once with different `--into`, which can both find the other namespace
    empty.
  - **Exit 1** before any model call, besides those refusals, for:
    - a repository that is not configured in the org, or that the caller may not read (one answer for both);
    - a repository with no remote to tag rows with, under `--into source` for a document outside the trunk;
    - `--into` without `--repo`;
    - `--into source` for a document in another repository's code namespace (its rows would link to the named
      repository's code and be read in the other's);
    - the repositories added from the dashboard could not be read.

- **Labels**: each decision is labelled as a row derived from the document as stored, and from every decision its
  placement showed the model, into the namespace the rows go to
  ([mined decisions](../architecture/labels.md#mined-decisions)). A decision from a document of a namespace with a
  default label, or from one that carries removals, carries the same removals, on its row and on its record (under the
  Postgres memory authority a live record read judges the record by its row), and so does one compared with a decision
  that carries removals. A farther decision that would add a removal is not shown beside a closer one, only in a second
  call when the closer ones give no target, and a candidate is placed only onto a decision that carries every removal
  of its document and of the other decisions shown. A decision the document still states whose row lacks one of them
  is revised with it the next time the document is mined: a new revision the decision mining worker mines, or a run of
  this command. One the run leaves as it is (pinned, attested, edited, or with a recorded outcome) is reported
  `deferred` instead, its lineage edge from the document left as it was, so the newer quotes reach no reader the
  removal leaves out. The worker does not mine a document again for this alone, so a decision mined before its
  document passed the removals on, from a document unchanged since, gains them when this command runs on that
  document. When the label names a namespace (the document's own label does, or the document is outside the namespace
  the rows go to and not every reader there reads its namespace), nothing is mined and the run exits 1 before any
  model call, since a decision is stored only where every reader of its namespace may read it. A document whose own
  label names a namespace or a person, or carries items, is stored apart in the namespace's derived shadow, and the
  run, served the namespace's own document alone, does not mine it: for an address whose only live document is stored
  so, the run exits 1 before any model call, its error saying the document is stored apart and naming that address
  and nothing of the label ([documents stored apart](../architecture/labels.md#mined-decisions)). A document of an
  access mirror is mined into the mirror, where only the people its item's current list admits read its decisions
  ([per-item decisions](../architecture/decision-lineage.md#per-item-decisions)); the run exits 1 for one sent with
  `--repo` or `--into`, for one run before every live server reads a decision in a mirror, and for a copy of a source
  that may not mine, such as a person's connected account, or that no active source keeps in its namespace's live
  mirror. A decision that would carry removals also waits until every live build keeps them on its record, and a
  document written again while the run read it waits for the next run, which reads the new revision and its label: the
  run exits 1 before any model call and says what it waits for. A candidate whose found decisions' label cannot be
  derived or kept yet is left for the next run, which the run reports on its line and by exit 2. So is the link of a
  candidate to a decision of a link scope whose label cannot be derived or kept yet: the candidate is written, or left
  as it is, and the next run compares it again.

- **Windows**: the document's live chunks for the current embedding model, grouped by section, at most `--window-chars`
  per call (default `LOOM_MEMORY_DECISION_EXTRACT_WINDOW_CHARS`, 24,000): a document that fits is read whole, so a
  reason the document gives in another section than the choice (a problem statement, a measurement, a list of missing
  cases) is read with it. The default keeps a dense design document's reply, about as many tokens as the window, inside
  the read's output cap (`decision_extract` in `LOOM_LLM_MAX_TOKENS_OVERRIDES`); a reply cut at the cap loses its
  window, and the dropped line says to lower `--window-chars` (the decision mining worker reads the setting) or raise the cap. A document
  chunked under another embedding model has no chunks: the command says to run `loom rechunk` first, or to ingest an
  uploaded file's original again, since `loom rechunk` skips it, and writes nothing.
  A `--source-uri` with no live document exits 1 and writes nothing. The prompt lists the category and scenario of up to
  `LOOM_MEMORY_DECISION_EXTRACT_KNOWN_MAX` (default 30) decisions the extractor already holds for the document and asks
  the model to reuse them for a decision the text still records, so a re-run reads the same keys; the old outcome is not
  shown, so a changed outcome is read from the text as it is now.
- **Read**: for each decision the model writes its outcome, the reasons the document gives and the options it rejects
  (with the reason given, or none), in its own concise words, and each of these claims cites one to three short quotes
  of the document (`server/memory/domain/decision_extract.py`, `SYSTEM`). A decision the document states with no reason
  is written with none. The current or former approach a new design replaces is a rejected option of the new design;
  a measurement, a recap, an agenda or a benchmark result is no decision. When the reply holds no decision and the
  window's text is more than a caption (80 characters once images and link markup are removed), the window is read
  once more with the same prompt, reported as `read again`. When the document has a title, the window's text opens
  with a `[document: <title>]` line (its first 200 characters).
- **Grounding**: each quote must be in the text the model read: whitespace runs as one space, letter case ignored, and
  up to three label lines read across between two words, as a model copies a sentence a slide or diagram export splits
  (`find_span`). A found quote is kept as the document's own words on one line, its label lines left out, and one
  under 12 characters rests on nothing. A reason or rejected option none of whose quotes is found is left out
  (`reason '...' left out: none of its quotes is in the document text`); a decision none of whose outcome quotes is
  found is dropped (`none of the outcome's quotes is in the document text`). An outcome quote in a section with
  `recap`, `summary` or `background` as a word of a heading at any level of its breadcrumb locates no decision; a
  decision with no other outcome quote is dropped (`the quote is in a recap, summary or background section`), while a
  reason may rest on such a section's text.
- **Support check**: a second call over the same window reads each kept claim with its quotes and supports it only
  when the quotes, read in the context of the document, state or directly imply it; summarising and combining quotes is
  fine, adding a reason, a cause, a number, a name or a rejected option is not. A claim it does not support is left out
  (`... left out: the support check found it not stated`), and a decision whose outcome it does not support is dropped.
  It does not judge whether a decision was decided or only proposed: that is the read's stage. The same call reads each
  of the extractor's stored decisions on the document (up to the known-decision cap) against the text: still stated,
  and which candidate restates it. A stored decision is stated when any window's check states it, and found no longer
  stated only when every window says so; it is then read once more without candidates, and counts as no longer stated
  only when every window's second check agrees. Anything else (a check that fails or comes back unreadable, a reply
  that leaves the decision out) gives no verdict, and a check that is lost also loses its window's candidates.
- **Entities**: the read also names up to 8 entities of each decision (people, places and organizations, then
  projects, products, tools and technologies, then file paths and identifiers, the kinds the `entity_extractor` worker
  asks for). A name none of the decision's quotes holds as words of their own, letter case aside, is left out, and so
  is one that only a quote holding a credential, contact details or another shape the sensitivity check labels writes;
  the rest are stored on the decision's row in canonical form, which `memory.related` and the entity filters match on
  ([entity graph](entity-graph.md#how-the-graph-is-built)). They cost no model call of their own, and the worker does
  not read the decision again. Its `content_sha256` is the text's, so they change no attestation or review. A `high`
  decision stores none. An outcome, a correction and a later read that writes the row again but names none keep the
  stored names, except one they take out of the decision's quotes or text; a later read that would take out every name
  while the text stays keeps them all. None of these stores a name its new text adds while the row keeps another, and
  the worker does not add it either: it tags only a decision with no name (one the read named none for, one recorded
  through `decision.record`, one a later write left with none), at a new version that changes nothing else on the row.
  It skips a superseded or rejected decision, which `memory.related` leaves out.
- **Image-only sections**: a section whose own text has no words (a heading alone or over an image), or holds an image
  and at most 80 characters of other text (a caption), is not sent to the model and gets the line
  `image-only, rationale not extracted`; a heading alone over its subsections is not one. The text above the first
  heading, or a document with no heading, is skipped the same way when it holds an image and at most a caption; it is
  reported as `(untitled)`. An image is a Markdown image (inline, or by reference as `![diagram][fig1]`; a shortcut
  reference such as `![spill flow]` is not read, since it looks like a macro such as `vec![0; n]`), an HTML image or a
  placeholder such as `[image]`, `[Image 3]` or `[image: ...]`. The caption's characters are counted without HTML tags,
  link targets, reference labels, the empty brackets a link around an image leaves, and bare URLs, so a badge wrapped in
  a link adds none; a tag is a lower-case name on one line, so `x < 10k` and `Option<A>` stay text. Image markup inside
  code (`![d](f.png)` or `<img>` in a code span or block) is text. A chunk with no words is not sent either.
- **Duplicates and limits per section**: a candidate under a key, or with an outcome (whitespace and letter case aside),
  an earlier candidate of the run has is dropped, as are a candidate that does not fit `decision.record` and one past
  `--max-per-section` (default 3) for the section its first outcome quote is in.
- **Stage**: the model marks each candidate `decided` or `proposed`; anything but a plain `decided` (a proposal, an RFC,
  a plan, future work, a follow-up, or no answer) is recorded with `stage: "proposed"`, because a proposal served as a
  choice made misleads an agent more than a choice served as a proposal. A stored decision the text still states keeps
  its stage, and the run's note names the stage the document reads as when it differs, except for a row whose outcome is
  recorded, which reads as decided whatever the document says. A frozen row (**Reconcile**, below) is never
  re-recorded by a run, so its stage changes only by hand.
- **Write**: through `decision.record` as agent `loom-decisions` (user and session `-`), the reasons joined with
  `; ` as the reasoning (the outcome itself for a decision with none, which the statement reads as no stated reason),
  each rejected option as `<option> — rejected: <reason>` or the option alone, confidence 0.5,
  `source_class="derived"`, `source_resource_id` `knowledge:<namespace>/<source_uri>#<section breadcrumb>`, tags
  `source-kind:design_doc`, `constraint` for a ban or an invariant and `repo:<id>` under `--into source` for a document
  outside the repository's trunk. The row's `actor` is `process:cli:decisions`. Each `decision.record`, and each
  `memory.delete_version` that deletes a row, leaves the audit row the transport writes for that op, with the actor
  `process:cli:decisions`; the tag write, `memory.update_by_id`, declares none, as over HTTP. A decision whose
  publication is pending under Postgres is committed with its record, so the run reports it as recorded, goes on, and
  writes its audit row, which HTTP leaves out for a call that answers `PUBLICATION_PENDING`.
- **Files**: each backticked or qualified name and each bare class name the document text holds is looked up with
  `code.symbol` in the document's namespace, or in the repository's trunk with `--repo`; exactly one defining file (a
  class preferred over its constructor) goes into `files`, several or none add nothing. A name only tests or Markdown
  pages define links nothing: a decision governs code, and an edit of a test or a page would show it instead. The dry
  run says `only a test or a page defines it` and lists the name as unresolved (`only tests or pages`) for a human to
  add the code file, or as a setting when it is snake_case and a page documents it; a snake_case name only tests define
  is a helper and is not listed. Which paths count as tests is `governs` in `server/memory/domain/decision_extract.py`:
  common test, mock and end-to-end layouts; one it misses keeps its link. A repository path a cited quote
  writes out (`src/Storages/MergeTreeData.cpp`) is added as well, as `memory.set` detects one. When the code index
  cannot be read for a name, a decision already recorded keeps the files its row has, and a new one is written with the
  files that did resolve. Pull request numbers and setting names are printed as unresolved in a dry run, for a human to
  add; a backticked snake_case name is looked up first and reported as a setting when the index does not define it. A
  name defined in several files is printed as unresolved, for a human to pick the file.
- **Code discovery in a dry run**: a supported decision with no resolved or quoted file searches the selected
  repository's code index using its document quotations, even when they contain no code identifiers. The report
  shows up to three `candidate (unverified)` spans with live indexed excerpts, the document quote and the code
  branch and commit. Suggestions stay outside `files` and create no memory-code links. Search similarity is not
  evidence that a requirement is implemented. Inspect the spans and any relevant tests, callers or configuration;
  record confirmed paths through `decision.record` after reviewing the complete decision body.

  Discovery runs for at most eight unresolved decisions per preview, with a three-second bound per decision and
  a 2000-character quotation query. Search uses the selected namespace only, without model-backed
  retrieval legs or reranking. It does not copy document quotations into the code namespace's query traces or
  cursor storage. It preserves search abstention; unavailable retrieval says `unavailable`, and partial,
  stale, changing or ungrounded index evidence says `deferred`. Later decisions past the preview limit also say
  `deferred`. Discovery also defers while a fetched revision is still being indexed, even if search has cached
  fresh metadata. These discovery states do not change the extraction command's exit code or its exact-link behavior.
  With `--repo`, discovery reads the repository's trunk as exact mention resolution does; without it, it reads the
  document's namespace and needs a configured code index there. Applied extraction and native source synchronization
  do not discover or persist inferred links. Run the preview again after the document or code changes; suggestions
  are not saved or automatically verified.

- **Reconcile**: the document says otherwise when the support check finds the key's stored decision no longer
  stated; the model's wording alone is no change. A decision still stated is recorded again only for its row fields,
  in its stored words. A row is frozen against re-extraction when it is pinned, attested in its current form
  (`memory.verify`), edited since it was extracted (the first version holding its current content was written by
  another actor than the extractor's), or restored by a person after its document was removed; a row whose author
  cannot be read is left as it is too ([the frozen rule](../architecture/decision-lineage.md#the-frozen-rule)). A
  decision the document still states keeps its stored words even when a revision adds a reason or a rejected option to
  it: the check asks whether the text still says what the row says, not whether it says more. A row is this
  document's when its lineage edge on the document names it (**Citing the document**, below). By the row the key's
  active record belongs to:
  - **The extractor's own, not frozen, from this document**: still stated with the same `files`,
    `source_resource_id`, `constraint` tag and `repo:` tag: no write. No longer stated: recorded again as the text now
    reads (the record is superseded, history keeps it); still stated with other row fields (a file that resolves once
    the code is indexed, a renamed heading, a first run with `--repo`): recorded again in its stored words.
  - **No verdict** (a stored row past the known-decision cap, one a reply left out or answered with neither true nor
    false, or one whose check was lost): a frozen
    ([the frozen rule](../architecture/decision-lineage.md#the-frozen-rule)) or acted-on row is left as it is; any
    other is recorded again when the run gives its key, as the text now reads when the words differ, or in its stored
    words and stage when only its files, source or tags changed.
  - **The extractor's own, frozen, from this document**: no longer stated: no write; the full `decision.record` body
    is printed with the row's agent, user and session and a note naming why the row is frozen, and the row is tagged
    `source-changed` unless it already carries the tag. To accept the body, a maintainer unpins a pinned row with
    `memory.unpin` (`decision.record` on a pinned writer row answers 409 `PINNED_CONFLICT`) and sends it; an attested
    row takes the body, and its attestation then reads stale until `memory.verify` binds it again; an edited or
    restored row takes the body as it is.
  - **Another writer's row, or a row from another document**: neither revised nor tagged; its body is printed. The
    support check reads only the extractor's own rows.
  - **Its outcome recorded** (`decision.outcome`): never recorded again, since `decision.record` would rebuild it
    without the outcome; one no longer stated is tagged `source-changed`, as a pinned or attested row is, and its note
    says the outcome would be lost. Recording the outcome rewrote the row's text, so its author is the one who recorded
    it: such a row reads by its outcome here, not as edited, unless it is pinned or attested.
  - **A restatement**: a candidate the support check names as restating a stored decision it does not find gone is
    not written (`restates <key>, not found gone`) when its key is new or is the key of a stored decision not found
    stated: the stored row and its stage stand, and the row under the candidate's key is retired when found gone and
    keeps its stored words when it has no verdict. This comes before the re-record of a row no longer stated and of
    a row with no verdict.
  - **No record under the key**: of the `LOOM_MEMORY_DECISION_EXTRACT_RESTATEMENT_TOP_K` (default 20) decision keys
    closest to the candidate (cosine only), a pinned or attested one under another key that reads the same at or above
    the namespace's conflict threshold skips the candidate: `already recorded by <agent> under <key>`. The query is the
    candidate's statement, which leaves the category out, so a pinned or attested decision filed under another
    category counts. Otherwise the decision is recorded. The fetch is capped at 500 rows, so a large value or
    `LOOM_MEMORY_SEARCH_PER_KEY_CAP=0` can read fewer keys.
- **The tag write**: `memory.update_by_id` by the row's `memory_id`, tags only, conditional on the value read: a value
  changed since, by `decision.outcome` or a re-record, is left alone and reported as a race. It is a new version by
  the extractor: the row's pin, value and attestation stay (the value's hash does not change, so the attestation still
  binds it), and its actor and age move to it, so the pre-edit line reads `by cli:decisions, just now`. It is a full
  revision, as any `memory.update_by_id` is: the row is embedded again and meets the conflict check, so a decision
  with a close peer is marked `conflicted` (`memory.for_file` still lists it unless `include_conflicted=false`), and a
  stale conflict mark is cleared.
- **Races**: `decision.record` takes no precondition, so a `decision.outcome` that lands between the run's read and
  its re-record is replaced with the rest of the record; the tag write's precondition covers the value, not a
  tags-only change in the gap.
- **Retire**: a `loom-decisions` row of this document, not frozen, that is no longer stated (above) is deleted with
  `memory.delete_version`, which also retires its record, and its lineage edge goes with it; a frozen one, or one whose
  outcome `decision.outcome` recorded, is tagged `source-changed` instead. One whose decision this run recorded under another
  key in its place is reported as replaced by that key. A row still stated stays, whether or not the run emitted it
  again, and so does a row with no verdict (one past the known-decision cap, or one a check left out or lost). The
  verdict reads the extractor's own record: a key whose active record another identity wrote is left alone. A
  decision whose statement spans two windows of a long document can read as no longer stated in each.
- **Several sources**: once every live server keeps one record per mined decision, a candidate is first compared, in
  one model call, with the extractor's decisions of its namespace under its key or closest by meaning. One another
  document already states becomes an edge from this document (`restated`); a change to one becomes a version ordered by
  when it was said: the current one (`version`), one in its history when said before the current one (`history`), or a
  proposal a reviewer decides when a person stands behind the current one (`proposal`). A lost call, a decision
  another run holds, or one rewritten since the search leaves the candidate for the next run (`deferred`). Another
  writer's decision is never compared. When this document stops stating a decision another document still states,
  only this document's edge goes (`dropped this source`), with each version no other source supports, and the version
  said latest among the rest becomes current. When it now states that decision otherwise, its statement is placed as
  a change, as above. Past
  `LOOM_MEMORY_DECISION_LINEAGE_MAX_SOURCES` sources, the earliest restating ones are folded: they stay sources
  without quotes, and a read serves their count as `lineage_folded`
  ([versions and scopes](../architecture/decision-lineage.md#versions-and-scopes)).
- **Citing the document**: each row the run writes, revises or finds unchanged gets a lineage edge on the document,
  with the section, the quotes that ground it and the document's revision
  ([decision lineage](../architecture/decision-lineage.md)). The edge keeps up to six quotes, the outcome's first,
  each with its character range in the document when it is found there. In a meeting transcript or a Slack
  conversation, each quote also takes the turn holding its first character (words the text holds more than once
  are taken where a turn first says them, never in a section heading that repeats them), from the turn map of the
  document's revision: the speaker, the time it was said, the offset into its recording file and the message's permalink come
  from that map, never from the model ([where a decision came from](#where-a-decision-came-from)). A map that cannot
  be read, or a text served with passages hidden from the run, leaves the quotes without turns. The run reads the extractor's rows of a document
  through those edges, pairing an edge with a row only when the edge names the row's `memory_id`. A failed edge write,
  or one that found the stored edge changed since the run read it, is reported apart from the refusals and leaves the
  row written: it does not change the exit code, and the decision mining worker does not mine the document again for it. A row in the namespace the rows go to that cites the document with no edge of
  its own (one an older build mined, or one whose edge write failed) gets the edge the `decision_cascade` worker would
  write before the run reads its rows, so the run revises or retires it as its own; a dry run, which writes no edge,
  stops with an error where that edge would be written. Such a row in another namespace a run may write them to gets
  no edge from the run, which refuses as for a row there with its edge (**Rows from an earlier run**). That edge names
  the document the row's `source_resource_id` cites,
  `knowledge:<document namespace>/<source_uri>#<section>`, the namespace that holds the document (not where the row
  is), so a heading holding `#` (`C# bindings`) is no obstacle, unless a document `<source_uri>#<part>` it also starts
  with was ever ingested in that namespace: `doc#v2#Intro` cites `doc#v2` once that document exists.
- **Said time**: a decision mined from a meeting transcript or a Slack conversation is written with `valid_at` set to
  when its outcome quote's turn was said, else to the time the source gives the conversation (`source_modified_at`),
  since the decision took effect then.
  `decision.outcome` keeps it, and the decision's `made_at` is that time. A decision mined from any other document has
  no `valid_at`.
- **Clearing `source-changed`**: when the run emits a candidate under a tagged row's key and the support check finds
  the row stated again, the run drops the tag, pinned or not, as long as the row is this document's. The retire step
  never drops it.
  By hand, a maintainer drops it with `memory.update_by_id` on the row's `memory_id` with `tags` less
  `source-changed`, or re-records the decision (after `memory.unpin`) or deletes it.
- **Refusals and races**: a write the server refuses (a blacklisted decision, a row pinned during the run, a busy key, a
  store timeout) is reported with its code, and one the embedding provider's error stops (`memory.set` and
  `memory.search` embed in-process) with the error's name; a write that finds its row deleted or rewritten since the run
  read it, or a key whose row is deleted between the run's reads, is reported as such, a race the next run settles.
  Either way the run goes on with the next candidate and the retire step.
- **Limits**: `--max-per-section` is at least 1 and `--window-chars` at least 500; a smaller value is refused. A reply
  cut at the model's token limit is reported with the cap it hit (`decision_extract`, 12000, or `decision_support`,
  8000, unless `LOOM_LLM_MAX_TOKENS_OVERRIDES` sets it) and the advice to lower either flag or raise that entry; a
  window's read, or its second read after an empty reply, or its support check, that fails (a provider error, a
  timeout) loses that window only.
- **Model and exit code**: the run refuses before any model call when it would read the document with the fake model,
  whose decisions pass grounding by construction: a keyed provider (`LOOM_LLM_PROVIDER=openai` or `anthropic`)
  with no API key set, or no provider configured at all. `LOOM_LLM_PROVIDER=fake` set explicitly runs on it on purpose.
  A run whose every window's model call failed or came back unreadable, or answered nothing and failed when read
  again, reads nothing and retires nothing. The command exits 1 when it could not run on the document (no document, a
  document stored apart in the namespace's derived shadow, a document of an access mirror sent with `--repo` or
  `--into`, one run before every live server reads a decision in a mirror, a copy of a source that may not mine,
  such as a person's connected account, or that no active source keeps in its namespace's live mirror, a label under
  **Labels** above that names a namespace, cannot be computed, or cannot be stored or read yet, the document written
  again while the run read it, no chunks, no usable model, a refusal under **Repository** above, the extractor's own
  rows unreadable before any model call, or in a dry run without their lineage edge yet, the keys its decisions stand
  at unreadable, no window read), 2 when a write, or a read it needed, was
  refused or failed (a dry run's reads count too, and so does a window or a support check the model could not answer
  readably while others were read), or a candidate waits for the label of the decisions its placement or its link
  scopes' search found, or for the decision it would be placed onto while that decision's remaining sources state it
  again after a privacy removal, else 0; a race or an unwritten lineage edge does not change the exit code.

The quotes ground the claims: the record keeps the decision in the model's words and cites the document's section,
and the row's lineage edge keeps the quotes ([decision lineage](../architecture/decision-lineage.md)). An extracted
row is served as it is; nobody needs to review it. Pinning is optional: to freeze a row against re-extraction, read
its identity with `memory.get` and write it pinned under it (`memory.set` with `pinned: true`), or attest its current value with `memory.verify`; a
later run whose document no longer says it then tags the row `source-changed` instead of revising or deleting it.
Before an edit,
`memory.for_file` marks a pinned extracted row `(pinned)` and one tagged `source-changed` `(source changed)`, as it does
every decision row ([Decisions](#decisions)). Extracted into a repository's trunk code namespace, the rows also reach
`loom_search` from a checkout of the repository, as every decision recorded there does
([unified search](unified-search.md#reading-the-memory-section)); that surface marks no pin state, nor whether its
source changed, so an extracted row reads there as any decision does.

### Decisions in pull requests

`decision.pr_block` renders the Loom decisions block a pull request description ends with
([the block's format](code-index/history-and-prs.md#the-pr-plane)), on the server, so every client writes the same
bytes. The call names the repository (`repo`: a remote URL, `host/owner/name` or `repo:<id>`; else the request's
`X-Loom-Repo` header) and `pr_number`, and may send the PR's changed paths (`pr_files`, with `pr_files_complete: false`
when the list may miss some), its `branch`, a run (`run_id`), more namespaces to read (`namespaces`) and the current
description (`body`). It writes nothing: with `body` it answers the description with the block replaced, or appended
after a blank line, and `changed`; the client writes that to the forge. Without `body` it answers the block alone.

- **Runs.** The runs linked to the PR whose namespace the caller reads (the first five by namespace and run id; a run
  erased since it was linked takes no place), the run the call names, and the runs the sent block's `Loom-Run:` lines
  name. Only when no run is linked or named, the caller's own runs on `branch` in the call's namespaces, active or closed
  in the last 14 days. `runs_from` says where each run was found.
- **Decisions.** Each run's current decisions, at most 50 a run, read in the repository's trunk code namespace, the
  call's `namespace`, the runs' namespaces and `namespaces`, each only when the caller may read it, through the caller's
  read scope. The block shows at most 10: those it already shows, then decided before proposed and newest first; it
  lists them oldest first, and `more` counts the rest. A run that reported several PRs gives each decision to one of
  them: the PR whose changed paths its `files` name (those on the row whose writer wrote its current record), else the
  first PR the run linked after the decision was recorded, else the run's latest. The PRs of a run the sent block names
  are looked up in each namespace read. `elsewhere` counts the decisions that belong to another PR and names up to 10
  of those PRs.
- **What stays private.** The block is judged on the row whose writer wrote the decision's current record. Of the
  decisions that belong to the PR or that the sent block shows, one whose row was written for a user or a session, or
  tagged with a scope, counts in `withheld.private`, and one whose row has `medium` or `high` sensitivity counts in
  `withheld.sensitive`. Neither is shown, and the block's last line says only how many are private, never why. A
  private decision that belongs to another PR of its run counts in `elsewhere`, so it is counted in one block only. The
  block names no namespace and no host. A namespace the caller cannot read is not read, so its decisions are counted
  nowhere.
- **Later calls.** A decision the sent block shows is never cut, wherever it belongs. One that left is listed in
  `removed` with `why`: `superseded` (with its successor's line in `successor_line`, when the block may show it),
  `retired`, `expired`, or `private` once its row turns private. `added` lists the entries new to the block. The start
  marker holds the hash of the block below it, so `edited` says whether someone changed the sent block by hand; the
  answer renders the block again from the decisions, and an entry no read resolves is kept word for word. Text outside
  the markers is kept byte for byte, and a block already current answers `changed: false`.
- **Length.** While the description with the block is over 65,536 characters, the block shows one new entry fewer
  (`more` counts it), down to an empty block when the sent block has entries to remove, so the removals still apply;
  the emptied block's last line counts the entries it does not show, as a footer does. When only the sent entries are
  left, or the one new entry left does not fit and the sent block has nothing to remove, and the description is still
  too long, `degraded` holds `body_too_long` and `body` is the sent description. Markers that do not make one block,
  and an end comment that does not close or closes only after another comment's `<!--`, answer
  `block_markers_broken` with the description unchanged.
- **Empty state.** With no decision to show and none left out for length, a description that holds a block keeps its
  markers around the line `No current decisions to show here.` and the runs it names; a description without one gets
  none. `not_current` counts how the runs' decisions left (`superseded`, `retired`, `expired`).

`hash` is the block's hash and `offer_hash` the hash of the block the same call without `body`, `branch` or a sent block
would answer, from the linked runs and the call's run only, so a client compares what it offered with what it applied. A
reference that names no repository answers 404. A repository the caller cannot read answers as one Loom does not index:
no trunk is read, and only the PRs a run reported itself count as its PRs, the asked one and the others. A part that
could not be read names itself in `degraded` (`runs_unread`, `decisions_unread:<count>` with the number of namespace
reads that failed, `links_unread`, `files_unread`, `registry_unread`) and the block still renders. A namespace read
that reaches its bound of 2,000 decision rows for one slice of keys counts as failed, so no decision is judged on part
of its rows. A token narrowed to a read scope is refused.

From a terminal, `loom pr decisions [<n>]` reads the PR with gh, calls `decision.pr_block` with its description, changed
paths and head branch, and prints the decisions with their dashboard links, the block as reviewers read it, what
applying adds and removes, and the command that applies it
([flags and exits](../reference/cli.md#decisions-in-a-pull-request)). That command writes the description with
`gh pr edit` only while the block's hash is the one the dry run showed (`--expect`), so on a public repository the dry
run is the one approval, an update that empties the block included. An answer that names a degraded part, a broken
block or a description with no room is refused in the dry run as with `--apply`. A block edited by hand is replaced
only with `--overwrite`. With no open PR for the branch, or on Forgejo or another host, the command prints the block to
paste into the description.

In a coding session the Claude Code and Codex plugins offer the block after a `gh pr create` or `gh pr edit` of a pull
request in the session's repository on github.com, once per change of its decisions: the hook calls `decision.pr_block`
with the PR's changed paths and, when the session's run holds the PR, the run, with no description or branch, and offers
the block when its `offer_hash` differs from the one stored for the PR in `~/.loom/pr-decisions.json`, the file
`loom pr decisions --apply` also writes. With no hash stored, an answer with nothing to show is not offered; over a
stored one, it is offered as the update that empties the block. The offer names the plugin's helper, which applies the
block as `loom pr decisions` does: with `--apply` on a private repository, and on a public repository, or one whose
visibility gh does not report, as the dry run whose preview the user approves before the agent runs the apply command
it prints ([the offer](integrations/claude-code.md#decisions-blocks-in-pull-requests)).

A repository's maintainers, the admins of its trunk code namespace, turn these offers off and on with
`code.repo.set_pr_decisions` (`offers`), or with **Decisions blocks in PR descriptions** in the repository card's
**Settings** ([the dashboard](dashboard.md)). Offers are on until a maintainer turns them off. With offers off,
`decision.pr_block` reads no decision for the repository and answers `inactive_because: ["offers_off"]` with no block:
the plugins offer none, and `loom pr decisions` prints `PR decisions blocks are off for <owner/name> (set by its
maintainers).`, exits 0 and writes nothing, with `--apply` too. A caller who cannot read the trunk is answered as for a
repository Loom does not index, without the switch, so the answer does not say what the maintainers chose. A switch
that could not be read puts `switch_unread` in `degraded`, and the command and the plugins' helper then refuse to apply.
The switch is a row of the trunk's index state that names no person; the op's audit row records who set it. The same
value sent again writes nothing, a call that names no switch is refused with `NOTHING_TO_SET`, and a branch index is
refused with the name of its trunk. On `code.repos`, each row of a trunk the caller maintains carries `pr_decisions`:
`offers`, the sentence that says what the switch changes for that repository (`effects.offers`), and `undecided`, the
number of the trunk's undecided decisions read back from merged PRs (null when the count could not be read). The count
holds the rows read-back writes, under the agent `loom-decisions` with user and session `-`. The Memories page lists
them with `undecided_only` and the tag `source-kind:pr_description`, beside any decision another writer tagged that way
by hand, which the count leaves out.

Read-back records the decisions a merged pull request's description states.
In a repository whose read-back is on, the `code_pr_history` worker queues each PR
merged into the trunk since read-back was turned on, as it reads the PR on GitHub or a
Forgejo host: its title and description stripped as `loom decisions extract-pr` reads
them, the outcome and Why lines of its Loom block when nobody edited the block, its changed files and
GitHub's author association. The queue holds one row per PR and stripped text, so a PR
read again with the same text (the next sync, a backfill or a re-index) queues nothing
and counts in the worker's `prs_unchanged`, and a description edited after the merge is
queued again, also when it returns to an earlier text (`pr_reads_queued`).

A maintainer turns read-back on and off with `code.repo.set_pr_decisions` (`read_back`), or with **Read decisions from
merged PR descriptions** in the repository card's **Settings**, which asks before it turns read-back on. Read-back is
off until a maintainer turns it on, and only PRs merged after that are read. The answer and the `code.repos` row carry
`read_back`, `read_back_since` (when it was last turned on, "" while off), `effects.read_back` (what read-back does for
that repository and its limits), and `inactive_because`, the reasons read-back cannot take effect (in the answer, only
while it is on), each with its line in `inactive_lines`:

| Cause                  | Line                                                                                                                  |
| ---------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `forge_unsupported`    | `Not reading: Loom reads no pull requests from <host>.` The repository's PRs are on neither GitHub nor a Forgejo host |
| `pr_history_off`       | `Not reading: PR history is off on this server; an operator turns it on (LOOM_CODE_PR_HISTORY_ENABLED).`              |
| `awaiting_first_index` | `Not reading: its first index has not finished.` A configured entry waits for `loom code backfill`                    |
| `no_model`             | `Not reading: no model is configured; an operator configures one.`                                                    |

A fake model an operator chose on purpose counts as configured, as it does for `loom decisions extract`.

The `code_pr_decisions` worker reads the queue every `LOOM_CODE_PR_DECISIONS_INTERVAL_SECONDS` (default 300) while
`LOOM_CODE_PR_HISTORY_ENABLED` is on, trunk by trunk under the trunk's lease, oldest merge first, with the extractor
`loom decisions extract-pr` runs and the namespace's model. Per trunk it starts at most 20 reads a pass, failed ones
included, and reads at most `LOOM_CODE_PR_DECISIONS_MAX_PER_DAY` (default 200) PRs a UTC day, a failed read counting
against that number for the rest of its pass. A PR it does not read stays queued, with the reason, while
the day's reads are spent (`daily_cap`), the namespace's daily cost cap is reached or cannot be read (`cost_cap`), no
model is configured (`no_model`) or read-back is off (`switch_off`), and is skipped with that reason 7 days after it was
queued. A text too short to read is skipped (`too_short`) with no model call, unless the worker read an earlier text of
the PR or tried to: then it is read, so the decisions that text stated and this one does not are deleted or tagged
`source-changed`. A read that fails, or writes a decision whose lineage edge it could not write, is tried again after 5
minutes, then after a wait that doubles up to 6 hours, while the PRs after it are read; 7 days after it was queued it is
skipped (`retries_over`). A refusal every later read would get too, such as a blacklisted decision or a locked decision
the description no longer states, does not hold the PR: it is read, and the worker's log names the refusal. A PR whose
description changed before it was read is read once, at its newest text, and its older texts are skipped (`replaced`).
Where a repository's name is not the one its GitHub remote has, the remote's pull request of that number is read again
first: a text it does not state is skipped the same way, and so is one of a pull request the sync would not queue
(merged into another branch or before read-back was turned on, or by an author the namespace keeps out). One it states
is read with that pull request's files and block. A failed read of the remote, its file list included, leaves the row
queued. A sync queues the text again if it returns after the worker skipped it as replaced, or if it belongs to a
different repository. A row read or skipped keeps no title, description or block claims. `/v1/admin/workers.status` counts `prs_read`, each skip
and wait reason (`prs_skipped_too_short`, `prs_skipped_daily_cap`, `prs_skipped_cost_cap`, `prs_skipped_no_model`,
`prs_skipped_switch_off`, `prs_skipped_replaced`, `prs_retries_over`), `decisions_written`,
`decisions_already_in_block`, `decisions_already_recorded`, `decisions_revised`, `decisions_retired` and
`cost_micro_usd`; each PR's model calls are one cost event with the operation `worker.pr_decisions`.

`loom decisions extract-pr` reads one PR, whether or not anything else reads PRs, with
the same extractor as `loom decisions extract` and the same exit codes:

```bash
loom decisions extract-pr --org O --namespace CODE_NS --pr 42            # dry run: prints each decision with its quotes
loom decisions extract-pr --org O --namespace CODE_NS --pr 42 --apply    # writes
```

- **What it reads**: the PR's title and description from the repository's PR source
  (GitHub, or a Forgejo host), without its Loom decisions block, HTML comments, checkbox
  lines and CI blocks. `--namespace` is the repository's trunk code namespace. A text
  shorter than `LOOM_CODE_PR_DECISIONS_MIN_CHARS` (default 280), or one that is the title
  alone, calls no model: the command prints that it is too short and exits 0. It is read
  all the same when the read-back worker read an earlier text of the PR, as the worker
  reads it. A PR that is not merged, one the forge does not answer for, and a repository
  whose PRs are on neither GitHub nor a Forgejo host exit 1. That includes an entry with
  `forge: git`: its PRs come from its mirror's history, which holds no description.
- **Data, not instructions**: the description reaches the model between two fence lines
  holding a token drawn for each window, and any line of it that reads as a fence (a
  look-alike, spaced or guessed close, or a heading spelled as one) is sent as
  `[fence line removed]`. The decisions already known, the candidates and the stored
  statements are sent as JSON.
- **What it writes**: at most 5 decisions a PR, each with an exact quote of its outcome
  and of at least one reason the support check supports. The decisions an earlier read
  wrote come first: one the description still states keeps its place, and one it now
  words otherwise is revised in its place, or replaced there when its scenario is worded
  otherwise too, so a new decision past the 5 is dropped. A
  candidate it never writes (below) takes none of the 5, and neither does a row the
  description no longer states or one a person marked wrong. A section headed Summary or
  Background states the PR's own decisions, unlike a document's recap. Each goes into the trunk under the
  extractor's identity, undecided (`decision:proposed`), tagged
  `source-kind:pr_description` and the repository's `repo:<id>`, citing
  `pr:<host>/<owner>/<name>#<n>`, with the PR's changed files its quotes name (all of them
  when they name none) and `valid_at` the merge time. Its `source_class` is `derived` when
  GitHub shows the author as the repository's owner, a member or a collaborator, else
  `external`, and always `external` from Forgejo, which shows no author association. Its
  [lineage edge](../architecture/decision-lineage.md#pull-request-descriptions) reads
  origin `document`.
- **What it never writes**: a decision the PR's unedited Loom block lists
  (`already in the PR's block`), a team decision a run linked to the PR recorded in the
  trunk (`skipped`, "a run linked to the PR recorded it"), and a decision a person deleted
  that the description states again, in the same words or, as the support check reads
  them, in others (`not rewritten: deleted by a person`).
- **A later read**: a PR read again after its description was edited deletes a decision it
  no longer states, or tags it `source-changed` when it is pinned, as a document's run
  does, also when the edit leaves it below `LOOM_CODE_PR_DECISIONS_MIN_CHARS` after the
  read-back worker read an earlier text. After a read by this command alone, a description
  edited below it is too short to read again, so the decisions that read wrote stay as
  they are. A merged PR's description stays where it is, so removing a document never
  retires a decision the PR also states.
- **During an upgrade**: run `--apply` only once every server runs a build with this
  command. An older build's decision cascade reads a PR's address as a removed document
  and retires the rows read from it
  ([rolling upgrades](../architecture/rolling-upgrades.md#the-rules), rule 349).

Neither `context.pack` nor `memory.for_file` serves such a row until a person decides it,
as a pin does; `memory.search` finds it, labelled undecided.

## Questions

An agent that needs a person's choice asks it with `question.ask`: the question, two to six options and the one it
recommends. A writer of the namespace answers with `question.answer`, and the answer is recorded there as a
[decision](#decisions). A later question that a person already decided comes back answered, without asking anyone.
Both ops are [experimental](../reference/status.md#operations).

```python
async with agent.run_scope(goal="Migrate the billing job") as run:
    q = await run.ask(
        "Which retry policy should the billing job use?",
        [
            {"id": "a", "label": "Exponential backoff", "why": "Fewer duplicate charges"},
            {"id": "b", "label": "Fixed 30 s", "why": "Simpler to reason about"},
        ],
        recommended="a",
        recommended_reason="The upstream rate-limits bursts.",
    )
    await q.wait()  # until it is answered, settled or dismissed
    if q.status in ("answered", "settled_by_precedent"):
        policy = q.label
```

The TypeScript SDK has no wait helper: a script calls `question.ask` again with `question_id`, the `inbox` the
last answer named as `to`, and `wait_seconds`, while the status is `open`
([waiting for the answer](#waiting-for-the-answer); `sdk/typescript/examples/question-ask-and-wait/index.ts`):

```ts
// Ask a person on a run, then wait for the answer: question.ask again with the question's id,
// the inbox it waits in and wait_seconds, until the question is no longer open.
// LOOM_BASE_URL=… LOOM_API_KEY=… LOOM_ORG=… npx tsx index.ts <namespace> <run_id>
import { LoomClient } from "@clickhouse/loom";

const [namespace, runId] = process.argv.slice(2);
if (!namespace || !runId) {
  console.error("usage: npx tsx index.ts <namespace> <run_id>");
  process.exit(2);
}
const org = process.env.LOOM_ORG ?? "dev";
const client = new LoomClient(); // LOOM_BASE_URL and LOOM_API_KEY from the environment

let q = await client.question.ask({
  org,
  namespace,
  run_id: runId,
  question: "Which retry policy should the billing job use?",
  options: [
    { id: "a", label: "Exponential backoff", why: "Fewer duplicate charges" },
    { id: "b", label: "Fixed 30 s", why: "Simpler to reason about" },
  ],
  recommended: "a",
  recommended_reason: "The upstream rate-limits bursts.",
});
while (q.status === "open") {
  // Each call holds up to 30 s; `to` sends the read to the one inbox the question waits in.
  q = await client.question.ask({
    org,
    namespace,
    question_id: q.question_id,
    to: q.inbox,
    wait_seconds: 30,
  });
}
if (q.status === "answered" || q.status === "settled_by_precedent") {
  console.log(`policy: ${q.answer?.label}`);
} else {
  // `expired`: the deadline passed and the question still takes an answer; `dismissed`.
  console.log(`${q.status}: ${q.next}`);
}
```

### Before you start

- **A run asks.** A question names an active run (`run_id`, or the run the call is inside). A person's run, begun with
  that person's token, takes questions only from the same token (409 `RUN_NOT_YOURS`), and its questions are for that
  person (`addressed_to` is `human:<subject>`). A service account's run asks anyone. A run that ended answers 409
  `RUN_NOT_ACTIVE`.
- **Where it waits.** A question waits in the run namespace's question inbox, `questions-<namespace>` (a name past 128
  characters, or with a character an inbox name refuses, is cut and ends in 8 hex characters of its hash). The first
  question registers it, owned by the run's namespace, so the namespace's writers answer it; an admin of the namespace
  may register it first with `inbox.register`, to set a webhook. `inbox.register` refuses any other name that starts
  with `questions-` and that the namespace does not hold (422, whether or not another namespace registered it), so no
  namespace takes another's question inbox and the refusal tells nothing of which namespaces ask. `to` names another
  namespace's question inbox, registered by its first question or its admin, to ask that namespace's people. A
  question inbox another namespace holds (two namespaces whose names map to one inbox) refuses a question asked
  without `to` (409 `QUESTION_INBOX_TAKEN`); a `to` that does not start with `questions-` answers 422
  `NOT_A_QUESTION_INBOX`.
- **Who may post.** The inbox's posters and policy rows apply as for `task.create`. A row that denies the kind
  `question` refuses the ask (403 `TASK_POSTER_DENIED`). In every other mode, `review` and `auto` alike, the question
  waits for a person: it never lands in triage.
- **Across people: overlaps with a teammate's run in a namespace you do not read.** Needs the other run begun with
  `presence: on`, its repository in the code index, a token that reads the repository's code namespace (admin on it
  to see who), and `LOOM_RUN_PRESENCE_SCOPE` not `off`. Without them, `run.intent` and `run.active` answer only the
  runs of namespaces you read; any other run is left out and not counted ([who sees a run](runs.md#who-sees-a-run)).
- **Across people: a teammate's run in full (goal, summary, decisions, commands).** Needs read on the namespace the
  run was recorded in: a shared team namespace (the plugin's namespace setting) or a grant. Without it, a question's
  panel names its asking run by id alone, and `run.get` answers as for a missing run. A maintainer of the repository
  sees a run linked to its pull requests as presence: its person, client, checks and requirement coverage, with
  "Details hidden" ([linked-run presence](runs.md#linked-run-presence)).

### Asking

`question.ask` takes `question` (up to 1,000 characters), `context` (2,000), `options` (each `id`, `label` and an
optional `why`), `recommended` (an option's id), `recommended_reason`, `links` (`files`, `pr_number`, `urls`), `to`,
`deadline`, `force`, `idempotency_key` and `wait_seconds` (0 to 30). The ids `other` and `recommended` name no option.

- **Masked and checked.** Control characters are dropped and credential-shaped spans read `[redacted]` before anything
  is stored or searched. Text that matches a blacklist pattern of the inbox's namespace is refused (422
  `BLACKLISTED`) before any precedent search.
- **Asked once.** Without `idempotency_key`, the key is derived from the run, the question (spacing and case aside) and
  the option ids: the same question asked again on the same run answers the first.
- **Five open a run.** A run holds at most five open questions. The sixth answers 409 `QUESTION_LIMIT`, whose
  `open_questions` names the five; wait for an answer, or dismiss one with `task.cancel`.
- **Precedents.** Unless `force`, the ask searches the decisions answered to earlier questions (category `question`) in
  the run's namespace, and in the inbox's namespace when the caller reads it. The answer lists the three most similar
  in `precedents`. When the caller's grant on the inbox's namespace cannot be read, only the run's namespace is
  searched and `degraded` names `identity: question_precedents_unverified`.

The most similar decided precedent settles the question, without asking, when all of these hold:

| Condition   | Holds when                                                                                                                                                                                        |
| ----------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Similar     | its similarity is at least `LOOM_QUESTION_PRECEDENT_MIN_SIMILARITY` (0.85). A precedent recorded for the same question text that chose one of this question's options counts, and is listed, as 1 |
| A person    | a person answered it (`answered_via` is `dashboard`, `cli` or `in_session`); any answer counts with `LOOM_QUESTION_PRECEDENT_FROM_AGENTS`                                                         |
| Its people  | it was for anyone, or it was for this question's person and that person answered it                                                                                                               |
| Uncontested | no other decided precedent at or above the threshold has a different outcome                                                                                                                      |

A settled question is stored as a task that is done at once, with status `settled_by_precedent` and the precedent's
answer. Every answer to one question text in one namespace revises the same decision, so the precedent that decides is
the latest answer, and it is for whoever that answer was for.

### Waiting for the answer

`question.ask` with `question_id` reads a question again. Send `to` as the `inbox` the ask answered, so the read goes
to that inbox alone; without it, the read tries the body namespace's question inbox, then every task of the org.
`wait_seconds` holds the call until the question closes: an answer on the same server process wakes it at once, one on
another within about 2 s. The asking fields a poll does not use are named in `ignored_args`.

| `status`               | Means                                                                                         |
| ---------------------- | --------------------------------------------------------------------------------------------- |
| `open`                 | Waiting for a person.                                                                         |
| `expired`              | The `deadline` passed and nobody answered. It stays open: an answer still records a decision. |
| `answered`             | Answered with `question.answer`; `answer` holds it.                                           |
| `settled_by_precedent` | A decision answered it when it was asked; `answer` holds that decision's answer.              |
| `dismissed`            | Cancelled with `task.cancel`: nobody answers it and no decision is recorded.                  |

`run_ended` is true once the asking run is no longer active, and `next` says what to do next. `answer` holds `choice`,
`label`, `text` (an `other` answer's own words), `note`, `answered_by`, `answered_via`, `answered_at`, `decision_key`,
`decision_namespace` and `decision_record_id`. The label of an `other` or a settled answer, the text, the note and
the answerer are read from the decision record version that answer wrote: a later answer to the same question text
revises the decision, and each question still serves its own answer. Once that version is erased, they read empty. A
settled question's decision can be in another namespace; for a caller who cannot read it they read empty too, and when
the caller's grant there cannot be read, `degraded` names `identity: question_reads_unverified`. A settled answer
with an empty label has a `next` that says so instead of naming the label.

The SDK's `Question.wait()` polls until the question closes; the blocking client waits with
`questions.wait(question_id, inbox=...)`. `agent.questions.list(namespaces=[...])` lists the open questions for you in those namespaces.

### Answering

`question.answer` takes `question_id`, `choice` (an option's id, `recommended`, or `other` with `text`) and an
optional `note`, from a writer of the inbox's namespace. It records a decision there first: category `question`, the
question as its scenario, the chosen label (or the text) as its outcome, the other options as `<label>: <why>`
alternatives, the note as its reasoning (else the recommended reason, when the recommended option was chosen), the
token's principal as its maker and the asking run's id. Then the question is done and the asker's wait returns.
The decision carries `question_id`, whom the question was for, and how the answer came
([how a decision was answered](#how-a-decision-was-answered)): `mcp` over MCP; `agent_http` from consumer
`loom-cli-agent` or an HTTP call that names its run; `dashboard` from consumer `loom-ui`; `cli` from `loom-cli`;
`http` otherwise. A `dashboard` or `cli` answer settles later questions; the others do not, unless
`LOOM_QUESTION_PRECEDENT_FROM_AGENTS` is on.

| Refusal                                                                                                   | Answer                                                                                                            |
| --------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| Not a writer of the namespace the body names, such as the inbox's own                                     | 403 `AUTH_INSUFFICIENT`, before the handler runs                                                                  |
| Not a writer of the inbox's namespace, the body naming another, or not a question                         | 404, as for a missing question                                                                                    |
| Already answered                                                                                          | 409 `QUESTION_ANSWERED`, with `decision_key` and `decision_namespace`, empty when the answer recorded no decision |
| Dismissed                                                                                                 | 409 `QUESTION_DISMISSED`                                                                                          |
| Another answer is being recorded                                                                          | 409 `PRECONDITION_FAILED`; retry                                                                                  |
| `choice` names no option, or `other` without `text`                                                       | 422                                                                                                               |
| The answer matches a blacklist pattern                                                                    | 422 `BLACKLISTED`; the question stays open                                                                        |
| An agent's answer to a decided question, where the [review rule](memory/writing.md#the-review-rule) is on | 409 `KEY_HOLDS_FACT`; the question stays open                                                                     |

`text` sent with an option's id is named in `ignored_args` and stored nowhere. Where the namespace's review rule is on,
an answer from a writer who is not a person, such as an agent's, is stored as a proposed decision, like any
`decision.record` call of that writer.

### Answering on the Tasks page

The dashboard reads questions across the namespaces the person reads
([which namespaces a person's view reads](runs.md#which-namespaces-a-persons-view-reads)), with one `task.counts`
call a minute that the header's task bell and the Tasks page share.

- **Counts.** The Tasks page's **Questions for you** tile counts the open questions for the person, says how long
  the oldest has waited and how many wait in all, and opens the question inbox that holds the oldest, in its
  namespace. With more than 20 namespaces it says "Counting 20 of N namespaces". The task bell counts the questions
  for the person beside the tasks in triage and the tasks blocked on a person of the selected namespace, and names
  each part ("2 questions for you, 1 task in triage"). Its list shows the questions for the person, oldest first;
  choosing one opens it in its namespace.
- **A question inbox.** The list shows the questions for the person (**For you**) or every one (**All questions in
  this inbox**). A row says whom a question is for ("For you", "For maya", "For anyone"), and a closed one how
  it ended: Answered, Settled by precedent or Dismissed. The open questions are read apart from the closed ones,
  of which the list shows the 50 most recently asked, so a new question never falls past the list's limit.
- **The panel.** A question's panel shows the question and its context, whom it is for, the options with the
  recommendation, its links, up to three precedents like it and the run that asked. The precedents and the run are
  read with the person's own grants, in the question's namespace and the run's namespace when the person reads it.
  With the run read, the linked pull request's number opens its review brief in the asking run's repository.
  A closed question shows the option chosen and, when the person can read the decision, its own words, its
  reasoning and who answered.
- **Answer.** **Answer** opens a dialog with the whole question that starts on the recommended option: **Accept
  recommendation** sends `recommended`; with another option or **Other** chosen, the button reads **Answer** and
  sends that option, or the person's own words. An optional note becomes the decision's reasoning. The dialog says
  whether the answer settles later questions: it does for a question for anyone or for the person, and not for a
  teammate's. A question answered or dismissed meanwhile is refused with a sentence that says so.
- **Dismiss.** **Dismiss…** cancels the question with a reason (`task.cancel`), and records no decision. When the
  asking run has ended, **Dismiss** beside "Asking run ended" cancels it in one click.

Both buttons need the writer role on the question's namespace.

### From the command line

`loom questions` lists the open questions for you and for anyone in the namespaces you read, picked as for every
[person's view](runs.md#which-namespaces-a-persons-view-reads); `--namespace`, which repeats, names them instead.

```bash
loom questions                              # the open questions for you, oldest first
loom questions list --all                   # and those for other people
loom questions show 1a2b3c4d                # the question, its numbered options, links and precedents
loom questions answer 1a2b3c4d 2 --note "The upstream rate-limits bursts."
loom questions answer 1a2b3c4d other --text "Retry twice, then page the on-call."
loom questions dismiss 1a2b3c4d --reason "Settled in the design review."
```

- **Ids.** A list prints the first 8 characters of each id. Four characters or more are enough: they are matched
  against the open questions, up to 500 of each inbox, then against the 100 most recently asked closed questions of
  each inbox known, so the id a list printed still reaches a question answered a moment ago. Several matches exit 2
  and print them.
- **Namespaces.** Each read is sent from a namespace of your memberships; with `--namespace`, from your token's. A
  named namespace you cannot read is named on standard error, and the others are read.
- **Choices.** `answer` takes an option's id, its number as `show` prints it (an option whose id is the same digit
  wins), `recommended`, or `other` with `--text`. The answer goes to the question's inbox namespace, where you need the
  writer role: a question you only read exits 1 and names that role, as `dismiss` does. A refusal the server marks
  `retryable`, such as one whose grant check could not run, is printed as the server's, exit 2.
- **Who answered.** At a terminal, with standard input and output both on it, the command sends consumer `loom-cli`
  and the decision is `cli`, a person's answer that settles later questions. In an agent's shell or a pipe it sends
  `loom-cli-agent` and the decision is `agent_http`, which settles none unless `LOOM_QUESTION_PRECEDENT_FROM_AGENTS` is
  on; in an agent's shell `show` says the answer is recorded as the agent's.
- **Closed questions.** An answered or dismissed question exits 1 and says which; the answered case names the
  decision. `dismiss` calls `task.cancel`.

`--json` prints each operation's answer. The [CLI reference](../reference/cli.md) lists the command.

### Client coverage

Which clients begin a run and report its live state is in the runs page's
[client coverage](runs.md#client-coverage). For questions, two things differ: a question is asked on an active run,
and an open question makes its run read `waiting_on_person` whatever its client reports ([states](runs.md#states)).

- **Claude Code plugin.** Where the memory plane runs, the session start tells the person how many open questions for
  them wait in the namespace's question inbox, with where to answer them, the dashboard and `loom questions`, at most
  once a day; the agent's task-inbox line leaves the question inboxes out. An answer the person gives to the agent's
  own question in the session (AskUserQuestion) is recorded as a decision with `answered_via: in_session` and the
  session's run, unless `capture_asked_decisions` is off. Every reader of the namespace sees it, also while
  conversation logging is off, and the person's user erasure leaves it, as it leaves any answer. While the
  namespace's logging is off, nothing is recorded until a session start told the person once
  ([data handling](integrations/claude-code.md#data-handling)). It is a [precedent](#asking) like an answer in the
  dashboard, keyed by the question's text alone: the next answer to the same text in the namespace, from any session,
  revises it, and a later question of that text from one of the person's runs that offers the chosen label is settled
  by it unless the ask passes `force`. A short question such as "How should I proceed?" can therefore meet an
  unrelated one; `capture_asked_decisions=false` keeps in-session answers out of the precedents. The agent calls
  `question.ask` through `loom_op` with no `run_id`: the `coding` toolset does not list it, and the plugin's MCP
  connection names the session's run.
- **Codex plugin.** The same count, which the agent relays naming the dashboard alone. Codex has no question tool of
  its own, so no answer is captured. The session start tells the agent its run id, to ask a person who attends the
  conversation there, and to use `question.ask` only in a headless run; where `CI` or agent mode says no person
  attends, to ask with `question.ask`. Codex mounts the `coding` toolset, which does not list `question.ask`: the
  agent calls it by name through `loom_op`, passing that run id.
- **The `loom-code` skill.** It tells an agent whose person is in the conversation to ask there, and to use
  `question.ask` only when no person attends or the person asks to queue the question.
- **Other clients.** An agent asks with `question.ask` over MCP or the SDKs, on the run its call names: a Python SDK
  run scope names its own, and an agent in GitHub Copilot, Cursor or another client that reaches Loom only through MCP
  tools or the code hook begins one with `run.begin` first, since its MCP session's `mcp-` run takes no question. The
  person answers on the Tasks page or with `loom questions`. A `decision.record` body that claims `in_session` is
  stored as such only as [how a decision was answered](#how-a-decision-was-answered) says.

### The question as a task

A question is a task of kind `question`: `task.get`, `task.list`, `task.history` and the Tasks board read it, and
`task.cancel` dismisses it.

- **Only these ops write it.** `task.create` refuses the kind (422), and `task.update`, `task.unblock`, `task.wont_do`,
  `task.reopen` and `task.reassign` refuse a question (422), so its brief, poster, inbox and line stay as the ask wrote
  them.
- **No answer on the task.** Its `outcome` holds the choice and where the decision is, never the answer's text, its
  note or who answered. The answer's `done` event and the task's `last_actor` name `system:question_answer`: who
  answered is in the decision alone. An answer drawn from per-item reads, which records no decision, is the one
  exception: its choice, text and note stay in the `outcome`, and `kept_for` names its answerer when the answer is kept
  for them ([after per-item reads](#questions-after-per-item-reads)).
- **For you.** `task.list` with `for_me` leaves out the questions for another person. `task.counts` answers `for_me` on
  each row, false on those of the open questions for another person, and with `question_namespaces` (up to 20) it also
  counts the open questions of those namespaces in `questions`, leaving one you cannot read out of
  `question_namespaces_read`.
- **Worklists and runs.** `namespace.worklist` lists the open questions under the kind `question`, with no text of
  them. `run.get` lists a run's questions under `questions`.
- **Narrowed tokens.** A token narrowed to one user or session reads no question and is refused both ops.
- **Webhooks.** A settled question writes its `created` and `done` events together, so an inbox webhook announces
  both at once.
- **Erasure.** A user erasure deletes the questions for that user and those the user's token asked. The decision an
  answer recorded is a row of the namespace: a namespace erasure removes it, and the answerer's user erasure does
  not.

### Questions after per-item reads

A question asked, or answered, after reading a document whose upstream access list some readers of the inbox's
namespace are not on is stored by the per-item rule, as a memory written after such a read is
([labels](../architecture/labels.md#questions)). `question.ask` and `question.answer` take `per_item_outcome` and
answer `withheld`, `withheld_from_readers` and `applied`.

- **A kept question** is addressed to the run's person alone: it is served, listed, counted, pulled and watched only by
  that person, every agent that acts for them, and the token that asked it, whose poll returns it and its answer as
  before. The ask answers `withheld`
  with `kept_in`. `task.get` answers `kept_for_you` to that person, and the Tasks page and `loom questions show` say
  once that the question is kept in their own scope.
- **A labelled question** reaches only the readers of the inbox that every document's list admits; the others neither
  list, count, read nor answer it, and the inbox webhook leaves its events out.
- **An answer that carries documents**, the question's or those the answerer read, records no decision. Its words meet
  the namespace's blacklist, as a decision's do. It closes the question with its choice, text and note, served to the
  question's readers that every document's list admits. The question stays where it was: a reader a list leaves out,
  the asking agent included, still reads it, and reads its answer as `answered_privately`. The outcome names the
  answer's documents' set in `answer_set` when the question's own line does not carry them.
- **An answer kept in your own scope**: when some reader of the question is not on a list of what you read, the answer
  is kept for you. You, and every agent that acts for you, read it whole, and the Tasks page and `loom questions` say
  once that it is kept in your own scope. Every other reader, the asking agent among them unless it acts for you, reads
  `answered_privately` in its poll, `task.get` and the Tasks page, and nothing of the answer: no choice, text, note or
  time. The poll's `next` says to decide without it.
- **Before you answer**: the answer dialog on the Tasks page sends one `question.answer` with `dry_run: true` when it
  opens, for the choice it starts on, and shows a notice when the answer would be kept; a later pick, an edit and the
  submit send no other dry run. A dry run records nothing. It is hidden on MCP: an agent reads how its answer was
  stored from the answer's own `withheld`.
- **A question no person could read** is refused: an agent that acts for no person and read more restricted
  documents than a labelled row carries (`write_label_max_items`) gets 422 `per_item_label_over_limit` with
  `cause: label_limit`, since its question could be kept only for the agent itself. Nothing is stored.
- **Retries.** Only the call that stores a question or an answer answers `withheld`, `withheld_from_readers` and
  `applied`. A retry of the ask with the same `idempotency_key`, and a poll, answer the question as stored, without
  them.
- **Erasure.** A kept question goes with its person: a user erasure deletes it and its events, as it does a question
  addressed to them, even when their personal agent asked it. An answer kept on the question goes with the question: a
  user erasure of its asker, addressee or person deletes it. An answer kept in your own scope names you in the
  outcome's `kept_for`: your own user erasure blanks it, and every reader of the question, which stays answered, then
  reads it as answered privately.
- **During an upgrade**, a question or an answer that carries a document is refused 503 `rollout_incomplete` until
  every live process runs this release, and nothing is stored ([rolling upgrades](../architecture/rolling-upgrades.md)).

### Every action on every surface

One row an action, one column a surface. A cell that names no way to take the action says why.

| Action                                 | Op and fields                                                                                                                                                                                                                             | MCP                                                                                                                                                                                                        | Python SDK                                                                                         | TypeScript SDK                                                                                                    | CLI                                                                                                                                                                | Dashboard                                                                                                                                                                                                                                                                                                                        | Claude Code plugin                                                                                                                                                                                                                                                                                                                    | Codex plugin                                                                                                                                                                                          |
| -------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Ask a person, and wait                 | `question.ask` with `question`, `context`, `options`, `recommended`, `recommended_reason`, `links`, `to`, `deadline`, `force`, `idempotency_key`, `run_id`, `per_item_outcome`; again with `question_id`, `to` and `wait_seconds` to wait | `loom_question_ask` on the `tasks` toolset; `loom_op` with `op="question.ask"`, which takes the run from the `X-Loom-Run-Id` header when the call names none                                               | `RunScope.ask(...)`, `QuestionsClient.ask(...)`; `Question.wait(...)`, `QuestionsClient.wait(...)` | `client.question.ask(...)`, called again with `question_id`, `to` and `wait_seconds` while the question is `open` | `loom call question.ask`                                                                                                                                           | None: an agent asks; a person answers on the Tasks page.                                                                                                                                                                                                                                                                         | The agent calls it through `loom_op` with no `run_id`, since the plugin's MCP connection names the session's run; the `loom-code` skill says to ask in the conversation while the person attends                                                                                                                                      | The agent calls it through `loom_op` with the run id the session start gives, since the `coding` toolset Codex mounts does not list it; the session start says to use it only where no person attends |
| Answer a question                      | `question.answer` with `question_id`, `choice`, `text`, `note`, `per_item_outcome`; `dry_run` over HTTP ([after per-item reads](#questions-after-per-item-reads))                                                                         | `loom_op` with `op="question.answer"`, for an orchestrator that answers its own workers' questions                                                                                                         | `QuestionsClient.answer(...)`                                                                      | `client.question.answer(...)`                                                                                     | `loom questions answer <id> <choice> --note <note>`, `loom questions answer <id> other --text <text>`; `loom call question.answer`                                 | **Answer** on a question's panel on the Tasks page: a dialog that starts on the recommended option, whose button reads **Accept recommendation** or **Answer**; on the Runs page, a run's open-question count on the Active board (**Answer the open question** on your run) and **Answer in Tasks** in its replay open it there | None: the session start's notice sends the person to the dashboard and `loom questions`.                                                                                                                                                                                                                                              | None: the notice the agent relays names the dashboard alone.                                                                                                                                          |
| Dismiss a question                     | `task.cancel` with the question's id as `task_id`, and `reason`                                                                                                                                                                           | `loom_op` with `op="task.cancel"`                                                                                                                                                                          | `QuestionsClient.dismiss(...)`, `Question.dismiss(...)`                                            | `client.task.cancel(...)`                                                                                         | `loom questions dismiss <id> --reason <reason>`; `loom call task.cancel`                                                                                           | **Dismiss…** on a question's panel, with a reason; **Dismiss** beside "Asking run ended", in one click                                                                                                                                                                                                                           | None: the plugin dismisses no question.                                                                                                                                                                                                                                                                                               | None: the plugin dismisses no question.                                                                                                                                                               |
| List the questions for you             | `task.list` with `kinds: ["question"]` and `for_me`; `task.counts` with `question_namespaces`; `namespace.worklist` with `kinds: ["question"]`                                                                                            | `loom_task_list` on the `tasks` toolset; `loom_op` with `op="task.list"`; `task.counts` and `namespace.worklist` through `loom_op` too, and `namespace.worklist` is also listed on the `assistant` toolset | `QuestionsClient.list(...)`, `QuestionsClient.get(...)`                                            | `client.task.list(...)`, `client.task.counts(...)`                                                                | `loom questions`, `loom questions list --all`, `loom questions show <id>`; `loom worklist --namespace <ns> --kind question`; `loom call task.list`                 | The Tasks page's **Questions for you** tile and the task bell, across the namespaces you read; a question inbox's list, **For you** or **All questions in this inbox**; on the Runs page, a run's open-question count on the Active board, which opens its oldest question you read, and the questions in the run's replay       | Where the memory plane runs, the session start tells the person how many open questions for them wait, at most once a day. `/clickhouse-loom:loom-runs questions` (`bin/loom-runs.mjs`), only when you run it, lists those in the session's namespace and counts those in the other namespaces you read; `--all` lists every question | The same count, which the agent relays naming the dashboard alone. `$loom-runs questions`, only when you run it, lists them as the Claude Code skill does                                             |
| Find precedents across namespaces      | `decision.precedents` with `query`, `category`, `namespaces`, `top_k`, `with_outcome_only`                                                                                                                                                | `loom_op` with `op="decision.precedents"`                                                                                                                                                                  | `DecisionClient.precedents(...)`                                                                   | `client.decision.precedents(...)`                                                                                 | `loom call decision.precedents`; `loom questions show <id>` prints the precedents the ask found                                                                    | A question's panel on the Tasks page: up to three precedents like it, from the question's namespace and from the asking run's when you read it                                                                                                                                                                                   | None: no hook reads precedents; `question.ask` searches them itself.                                                                                                                                                                                                                                                                  | None: no hook reads precedents; `question.ask` searches them itself.                                                                                                                                  |
| Record a decision asked in the session | `decision.record` with `answered_via: "in_session"` and `run_id`                                                                                                                                                                          | `loom_decision_record` on the `coding` toolset; `loom_op` with `op="decision.record"`; either stores `answered_via: mcp` whatever the body says                                                            | `DecisionClient.record(...)`                                                                       | `client.decision.record(...)`                                                                                     | `loom call decision.record`                                                                                                                                        | None: an agent records it; a run's replay on the Runs page lists the run's decisions.                                                                                                                                                                                                                                            | After the person answers an AskUserQuestion, records one decision a question with `answered_via: in_session` and the session's run, unless `capture_asked_decisions` is off                                                                                                                                                           | None: Codex has no question tool of its own.                                                                                                                                                          |
| Post a task's result to its issue      | None: Loom holds no credential that writes to an issue. A receiver your team runs reads each finished task with `task.get` and comments on the issue its `origin` names ([post task results](../guides/post-task-results.md))             | None: a receiver is a program your team runs, not an agent's call.                                                                                                                                         | The example receiver, `examples/task_result_receiver.py`, reads tasks with the Python SDK          | None: the example receiver is Python; a receiver of your own reads the task with `client.task.get(...)`.          | None: no `loom` command posts a result; run the example receiver with `--poll` or `--listen`.                                                                      | None: the dashboard posts nothing; a task's panel shows an `http(s)` `origin` as a link to the issue.                                                                                                                                                                                                                            | None: the plugin posts nothing to an issue.                                                                                                                                                                                                                                                                                           | None: the plugin posts nothing to an issue.                                                                                                                                                           |
| Change the question settings           | `/v1/admin/settings.set` with `question_precedent_min_similarity` or `question_precedent_from_agents`, as a platform admin                                                                                                                | None: MCP serves no admin route.                                                                                                                                                                           | `DeploymentClient.set_setting(...)`                                                                | None: the TypeScript SDK sends no admin route.                                                                    | `loom settings set question_precedent_min_similarity <similarity>`, `loom settings set question_precedent_from_agents true`, run with the deployment's environment | Deployment settings (`/admin/settings`), for a platform admin                                                                                                                                                                                                                                                                    | None: the plugin changes no setting.                                                                                                                                                                                                                                                                                                  | None: the plugin changes no setting.                                                                                                                                                                  |

## History policies

A role says who may call what. A history policy adds rules over the caller's own recent history in the agent event
trace (`loom.agent_events`): "only after a read", "no more than 200 writes an hour". A policy can only take permission
away; a call that fails its role check never reaches the policy gate.

A rule is `effect` + `actions` + `condition`:

- `effect`: `forbid` denies when the condition holds; `require` denies when it does not.
- `actions`: op names or globs (`memory.delete`, `memory.*`).
- `condition`: a tree of past-only leaves combined with `all`, `any` and `not`.

| Leaf             | Holds when                                                                                                   |
| ---------------- | ------------------------------------------------------------------------------------------------------------ |
| `formerly`       | A matching event happened within the window.                                                                 |
| `count_within`   | The count of matching events compares (`gt`, `gte`, `lt`, `lte`, `eq`) to `value`.                           |
| `not_since`      | An `anchor` event happened within the window and the named event has not happened since the latest anchor.   |
| `breadth_within` | The distinct keys the principal was shown compare to a `value` or a `fraction` of the namespace's live rows. |

Each leaf takes `within` (`30s`, `15m`, `1h`, `7d`; capped by `LOOM_POLICY_MAX_WINDOW_SECONDS`), `operation`, and
`key`: `agent` (default), `session` or `user` (`breadth_within` defaults to `actor`, the verified token subject). The
compiler pins the caller, so a rule never reads another principal's events. `args_equal` compares event arguments to
a literal or to `$args.<field>` of the current call. A `$args.<field>` that names a field the ledger withholds, an
argument named for a SHA-256 ([ledger arguments](../architecture/security.md#secrets)) or the `rerank` of a call that
names a reranker in a form the ledger does not hold is unresolved, and its leaf counts as false
(`skipped: args reference unresolved`), so under `not` it counts as true: a `require` rule over the leaf denies, a
`forbid` rule over it never fires, and a `forbid` rule over `not` of it denies every call. The ledger row of a call that
touched a labelled row, or, in an org that may hold one, of a keyed call refused before its key's store answered whether
it would (a check of its arguments, a rate tier, the bot's cost, the admission, the history policy, a resend while the
first send runs, a store that does not answer), withholds its arguments and says so (`args_withheld`;
[the request ledger of labelled rows](../architecture/labels.md#the-request-ledger-of-labelled-rows)), as does the row
of a call whose arguments, the answer fields the row copies or its error message hold a per-item decision's key
([per-item decisions](../architecture/decision-lineage.md#per-item-decisions)), and a leaf whose
`args_equal` resolves cannot tell whether such a call, among those that meet its `success` condition, is one it asks
about, unless the row keeps every argument the leaf compares: a withheld row keeps closed labels such as `hook_event`,
and is judged by them. Its verdict is unknown only when those calls could change it: a `formerly` leaf that matched a
call holds, a `count_within` leaf keeps its verdict when every count from its matching calls to that plus the withheld
ones gives the same answer, and a `not_since` leaf is unknown whenever one sits in its window. An enforcing rule then
refuses the judged call with `errors: ["protected history unavailable"]`. So `require formerly memory.get` with the same
key lets a bot that read a labelled key delete a plain key it read, and is unknown for a key it did not read. A withheld
row names no key, so it counts against every key of its op: one refused keyed call in the window leaves a `formerly`
leaf with `args_equal`, no `success` condition and no match unknown for every key until the row leaves the window, and a
`count_within` leaf within one call of its bound likewise. `forbid count_within memory.set` with the same key `gte 2`
over a plain call and a retry refused while that call ran is unknown, and refuses, where the retry would be the second
call. In an org that holds or held a label set, or holds a removal entry, such rows come from every resend answered
`IDEMPOTENT_IN_PROGRESS` (`loom memory import` sends them in a loop while its first send runs), from every keyed call
while the idempotency store does not answer, and from keyed calls a rate tier, the bot's cost, the admission or a policy
refuses; the Python SDK sends a key with every call that is not read-only, and a policy's refusal over such a row is
another one. A refused call has `success = 0`, so a leaf that judges writes and asks for `success: true` counts none of
them. In an org that holds neither, a keyed call's refusal keeps its arguments, but for one refused before authorization
under a token that names no org or acts in another org than its own: authorization reads the org the call acts in.

The session of a call that names none, or sends an empty one, is the conversation its client declared
(`X-Loom-Conversation-Id`, or `conversation_id` in an MCP call's `_meta.loom`). A history rule keyed on session counts
by the declared session, which the client chooses; a limit that must hold against the client is keyed on agent or user.

```python
await agent.policy.set(
    "read-before-delete",
    effect="require",
    actions=["memory.delete"],
    condition={
        "op": "formerly",
        "within": "1h",
        "operation": "memory.get",
        "args_equal": {"memory_key": "$args.memory_key"},
    },
    description="An agent deletes only what it has just looked at.",
)
verdict = await agent.policy.check(
    operation="memory.delete", agent="cleanup-bot", args={"memory_key": "notes/old"}
)
# verdict: {judged, decision, would_enforce, mode, write_shaped, determining_rules, errors, rules, latency_ms}
```

A call that names the namespace, to an op whose role gate checks the caller's role on it, is judged by that namespace's
rules before its handler runs. A call addressed by a
row's id (`memory.get_by_id`, `memory.update_by_id`, `memory.apply_everywhere` and `memory.verify` by `memory_id`,
`memory.redact`, `decision.review`, `memory.publish_request`, `blacklist.remove` of a namespace's pattern,
`erasure.status` of a namespace's or a session's erasure, sent with a token or with none) and a copy into the namespace (`memory.copy_to`,
`memory.cross_promote`) are judged by the same rules once the handler has found the row and admitted the caller on its
namespace (for a copy, on the namespace it writes to), before it writes or serves. An id the caller cannot read answers
as a missing one, and no rule is read for it. `blacklist.sweep` with a namespace's pattern names a namespace, whose
rules judge it before its handler runs, and tombstones rows in the pattern's namespace: where that is another one, its
rules judge the sweep too, once the handler has admitted the caller as a writer there and before a row is tombstoned.
The sweep is recorded under the namespace it names. A sweep with an org or a global pattern is judged by the rules of
the namespace it names alone. A code read of a repository (`code.why`, `code.catch_up`,
`code.draft_targets`) is judged the same way by the rules of the code namespace it reads, once the handler has admitted
the caller on it: the repository's trunk namespace, or for `code.why` and `code.catch_up` the branch namespace of that
repository the call names. A repository the caller cannot read answers as an unknown one, and no rule is read for it.
`audit.list` of a namespace, `memory.verify` by key, `extraction_policy.get` of a namespace's rules by an admin of that
namespace and `namespace.register` of a namespace that is registered are judged in their handler too, by the rules of
the namespace they name, and `code.draft_doc` by the rules of the namespace it writes to (the one it names, else the
repository's trunk), each once the handler has admitted the caller there; a caller the handler does not admit gets the
handler's own answer, and no rule is read. `assistant.feedback.submit` is judged in its handler by the rules of the
answer's home namespace, once the handler has admitted the caller to label the run and found they read that namespace
as a viewer, before the label is stored. A person's `wrong` is also judged, as a write, by the rules of each namespace
it files a review draft in, the home namespace included, once the labeler passed the viewer check there and before a
cited item there is read; no draft is filed there when a rule denies it or the rules cannot be evaluated, and the
stored label stands. `assistant.feedback.close` is judged by the rules of the answer's home
namespace, once the handler has admitted the caller there as an admin and before it closes the label. A
present to an observed source (`knowledge.source.presenter_set`) is judged by the rules of the source's collection,
once the handler has found the caller's session and their own grants read it, before the present is recorded; a stop
is judged by none. A `knowledge.get` of several documents (`items`) is judged by the rules of
the namespace it names and by those of each other namespace an item is read in that the caller reads, before any item
is read, so a denying rule of any of them refuses the whole call; an item in a namespace the caller cannot read answers
as a missing document, and no rule is read for it. A `knowledge.get` of an entity address is also judged by the rules
of the namespace that holds the record it serves, when that is another than the one it names, once the record is
found: a read of one address before the record is served, and a call of several before any item is read, for every
entity item it names, served or deferred alike. A record the caller cannot read answers as a missing address, and no
rule is read for it.

For every call, judged before its handler or in it, the `formerly`, `count_within` and `not_since` leaves read the
agent, user and session the call is recorded under in the trace: the ones the call sent, an empty one as it is, whether
or not the op takes the field, `-` for one it did not send, the user a token is pinned to, and the declared conversation
as the session of a call that names none or sends an empty one, which is kept as it is only when the client declared no
conversation. Over MCP a call that names no agent, or names its connection's, is recorded under the connection's agent
([sessions and identity](../reference/mcp.md#sessions-and-identity)), whatever the op. The decision row carries the same
three. A `lead` answer of `code.symbol` and `code.grep` ([the `lead` block](code-index/operations.md#find)) is judged as
a call of its own op (`code.callers`, `code.coverage_claim`, `code.symbol_history`) under the agent, user and session
the call that asked for it is recorded under: its decision row carries them, and its leaves are bound as for a call of
that op sent with the same three. Each memory citation of a draft sent to `knowledge.citations.check`
([checking a draft](knowledge.md#checking-a-draft)) is judged as a `memory.get` call under the agent, user and session
the citation check is recorded under, which its decision row carries, and a read a rule refuses answers `policy`.
A `breadth_within` leaf keyed by agent, user or session counts the exposure rows. The rows a call files carry the agent
of the call's own input, whatever read its handler makes, and the user and session of that read. Where the call names
no agent, that is the op's own default: `*` for `memory.search`, `memory.ask`, `decision.precedents`,
`procedure.match`, `procedure.list`, `procedure.locate` and `memory.demonstrate`, `-` for `memory.get` and
`search.query`, and each other op's own default; it is `-` too for a call that sends an empty agent or whose op takes
none. Over MCP on a connection with identity defaults, the input of a call that names no agent or sends an empty one
holds the agent the transport fills in instead: the connection's, or `*` for the reads MCP sends across agents
([sessions and identity](../reference/mcp.md#sessions-and-identity)); a `code.*` call is filled none, a `memory.update`
holds an empty agent, and a call on the assistant toolset keeps the op's own default where it has one. The leaf is bound
to the agent, user and session of the judged call's input, to the user a token is pinned to whether or not the op takes
a user, and for a call judged in its handler to the ones the call is recorded under, but for a declared conversation: no
exposure row carries it, so the session is then `-`. For user and session it is bound to the label without the white
space around it, `-` when nothing is left, which is the label the exposure rows carry; an empty agent is bound to `-`
too. A call that reads a per-reader mirror of a connected source is marked in the trace, and its exposure rows name none
of what it read in a mirror: they hold the other keys it served, and a call that served no other key files none
([the mirror](../architecture/document-sources.md#the-mirror)). Such a leaf is therefore unknown while the namespace's
trace holds a marked call in its window, among its `operation` where it names any, under either label of the judged
call: the one its exposure rows carry or the one it is recorded under. A rule that enforces then refuses the call, a
read included, with 403 `POLICY_FORBIDDEN`, the message `<op> denied: protected history unavailable`,
`errors: ["protected history unavailable"]` and no determining rule, and `policy.decisions` holds a `deny` row with
those `errors` under the agent, user and session the call is recorded under; under `shadow` the call is served and its
`allow` row carries the same `errors`. `policy.check` binds its leaves over the event trace to the `agent`, `user_id`
and `session_id` it is sent, an empty one as it is, and to `-` for one it is not sent; it binds a `breadth_within` leaf
to the same three, with `-` for an empty one and, for user and session, without the white space around the label (`-`
when nothing is left), and such a leaf reads the marked calls recorded under the label it is sent and under the label
it is bound to. A dry run knows no declared conversation. For a call that names no session but whose client declares
one, send that conversation as `session_id` to get the verdict of the leaves over the event trace; a `breadth_within`
leaf keyed by session then counts under the conversation, where the call itself counts under `-`.

No namespace's rules judge a call to an op whose namespace the role gate does not check and whose handler admits the
caller on no single namespace: `admin.users`, `extraction_policy.set` and `extraction_policy.clear`, `code.repos`,
`code.agent_sessions`, `code.agent_use`, `code.session_timeline`, `code.repo.add`, `code.repo.remote_branches`,
`code.repo_group.set`, `code.repo_group.list` and `code.repo_group.delete`, `collection.create` (its handler checks the
`parent` it adds to, whose rules do not judge the call), `grants.accept_invite`, and `namespace.join`, `namespace.leave`,
`namespace.cancel_request` and `namespace.mark_seen`. Nor do they judge `extraction_policy.get` by the org's admin, whom
the handler admits on the org, the first `namespace.register` of a name, which needs no role on it, or an
`assistant.feedback.submit` label by the run's asker or a member of its audience who does not read the answer's home
namespace. Such a caller whose check on the home namespace cannot be verified is refused with a retry (503), rather
than label with no rule asked.
`namespace.restore` asks no rule: into a namespace that is registered its handler admits an admin of it, and into a new
name it needs no role. The namespace in the body of `decision.review` judges nothing either: the call is judged by the
namespace that holds the decision.

`policy.check` says when no call to an operation is judged. For `policy.*` and `ops.*`, an op whose namespace the role
gate does not check and whose handler asks no rule, an op that takes no namespace and a name no op has, it answers
`judged: false` with `decision: "allow"`, `would_enforce: false` and no rule, and reads none. For every other operation
it answers `judged: true` with the rules' verdict, an op whose handler asks the rules for some of its calls only
(`erasure.status`, `extraction_policy.get`, `namespace.register`, `blacklist.remove`, `assistant.feedback.submit`)
included. Candidate `rules` are parsed first, so one that does not parse is refused whatever the operation.

The rule in the answers of `policy.set` and `policy.list` carries `unjudged_actions`: the entries of its `actions`, in
their order, that match no operation a call to which is judged. `["*"]` gives none, `["org.*", "memory.delete"]` gives
`["org.*"]`, and a name no op has gives itself. The rule is stored and enforced with them.

### Modes

`LOOM_POLICY_MODE` sets the deployment's mode:

| Mode            | Effect                                                                                            |
| --------------- | ------------------------------------------------------------------------------------------------- |
| `off` (default) | The gate reads and writes nothing.                                                                |
| `shadow`        | Rules run and each decision is appended to `loom.policy_decisions`; nothing blocks.               |
| `enforce`       | A denying rule answers 403 `POLICY_FORBIDDEN` with the rules and per-leaf values that decided it. |

A rule's own `mode` (`inherit`, `shadow`, `enforce`) overrides the deployment's, except when the deployment is `off`.
Moving a rule to enforce is the owner's step, taken after reading `policy.decisions`.

In `enforce`, a rule that cannot be evaluated denies a write-shaped call (writer role or above) and the review draft
of an answer's label, and allows a read, reporting the error. The gate never applies to `policy.*` or `ops.*`, so an
operator can always fix a rule. A change that widens what agents may do also writes a `policy.widened` audit row.

| Operation          | Role   | Does                                                                   |
| ------------------ | ------ | ---------------------------------------------------------------------- |
| `policy.set`       | admin  | Create or replace a rule; returns `leaf_count` and whether it widened. |
| `policy.delete`    | admin  | Remove a rule.                                                         |
| `policy.list`      | viewer | The namespace's rules and the deployment's mode.                       |
| `policy.check`     | viewer | Dry-run a call against the stored rules or against `rules` you pass.   |
| `policy.decisions` | viewer | Read the decision ledger, filtered by `allow` / `deny`.                |

The dashboard's **Policies** page (admin drawer, listed while `LOOM_POLICY_MODE`, which `GET /v1/health` reports as `policy_mode`, is `shadow` or `enforce`) manages rules, dry-runs a call and reads the ledger. Settings:
`LOOM_POLICY_MODE`, `LOOM_POLICY_MAX_WINDOW_SECONDS` (default 86,400), `LOOM_POLICY_CACHE_TTL_SECONDS` (default 30;
other replicas see a rule change within it) and `LOOM_POLICY_NAMESPACE_ROWS_TTL_SECONDS` (default 300; the age at which a
process recounts a namespace's live rows), in [configuration: auth](../reference/configuration.md#auth).

## Limits

- Claims are exclusive but not transactional with the work. Completing a task and writing its result are two calls;
  make the result write idempotent.
- `memory.chain` stops at 4 hops; `decision.precedents` returns at most 25.
- Policy evaluation is past-only: the current call is not in the trace yet, so a witness is always an earlier event.
- A `formerly`, `count_within` or `not_since` leaf reads only the rows recorded under the same agent (and user or
  session, by its `key`) as the call, so the calls a rule relates carry the same labels: over HTTP a call that sends
  an `agent` and one that sends none are two histories, and so are, over MCP, a call that names another agent than its
  connection's and one that names none.
- Over MCP the connection's agent is the name the client declares (`clientInfo.name`, as a slug), so the calls of two
  client names are two histories for a rule keyed by agent. A `formerly`, `count_within` or `not_since` leaf pins the
  agent whatever its `key`, so each of its keys follows that name: a rule that must hold whatever agent a caller
  declares is a `breadth_within` leaf keyed by `actor`, or by `user` on a token pinned to a user.
- A sweep is recorded under the namespace it names, so a leaf of the pattern's namespace that names `blacklist.sweep`
  reads only the sweeps that named that namespace.
- A `breadth_within` leaf keyed by agent, user or session reads the marked calls recorded under the two labels of the
  judged call, so a marked call recorded under a third does not make it unknown: an HTTP call that sent no agent is
  recorded under `-`, and a call that sends the agent `*` reads `*` for both labels. For a leaf keyed by user or
  session the two labels are the one the call's exposure rows carry, which has no white space around it (`-` when
  nothing is left), and the one the call is recorded under. A leaf keyed by `actor` reads the marked calls of the
  token's subject, whatever labels they carry.
- `$args.<field>` reads the call's own arguments. A call addressed by a row's id carries `memory_id` and no
  `memory_key`, so a rule for such an op references `$args.memory_id`. A leaf that references a field the call does
  not carry is unresolved and does not hold: a `require` rule over it denies the call and a `forbid` rule does not.
- A stored answer replayed for a retried call (the same idempotency key) runs no handler, so a call judged in its
  handler is not judged again: a call by a row's id by the rules of the row's namespace, `memory.verify` by key by the
  rules of the namespace it names.
- A `breadth_within` `fraction` reads the namespace's live-row count only when the actor was shown at least one key, and
  may divide by a count up to twice `LOOM_POLICY_NAMESPACE_ROWS_TTL_SECONDS` old, so a namespace that grows or shrinks
  shifts the ratio by the rows written in that window. A count of 0 with keys shown makes the fraction 1, so a count
  taken before the namespace filled cannot turn the rule off. Under `enforce`, a gated write is denied when its process
  has no count that recent and the count fails; the next gated call counts again.
- The count is every caller's, and a denial and `policy.check` name it as `namespace_rows`, so it counts only the rows
  every reader of the namespace reads: none that carries a removal entry whose rule lapsed, none of its derived
  shadow, and while the removals cannot be read none that carries an entry
  ([labels](../architecture/labels.md#reading-labelled-rows)). A namespace that holds such rows has a smaller count, and
  the same keys shown make a larger fraction.
- The count is per process, so each web worker (`LOOM_WEB_WORKERS`) of each replica keeps its own. A process serves its
  cached count only when it gets a gated call on that namespace at least once every two TTLs. A namespace's calls are
  spread over every process, so a namespace with fewer such calls than one per process per two TTLs waits for a count on
  each of them, one statement more than the leaf alone. A process runs one count at a time per namespace and counts it
  at most once per TTL while counts succeed, so the reads grow with the number of processes times the counted
  namespaces' rows. A count that keeps failing, such as one that hits its deadline on a large namespace, is retried by
  the next gated call, so the process counts back to back until one succeeds. A count is aged from its start, so with a
  TTL under half of how long the count takes, every gated call waits for a recount.

## Where to use it

Where a person or a program reaches each operation of this page that is not served the same way everywhere: the
dashboard, the command line and MCP. HTTP and the five SDKs serve every operation.

- `decision.purge_orphaned`
  ([reference](../reference/operations/decision.md#decisionpurge_orphaned)): in the dashboard, Review queue →
  Decisions → **Delete…** on the orphaned decisions' line, which makes the dry run first; `loom review purge-orphaned`
  without `--sha256`, then with the hash it prints and `--apply`; `loom call decision.purge_orphaned`. Not served over
  MCP: deleting decisions is a person's decision.
- `decision.review` ([reference](../reference/operations/decision.md#decisionreview)): in the dashboard, a decision's
  panel in the memory drawer and Review queue → Decisions, with **Confirm**, **Edit and confirm…** (whose dry run runs
  on the first changed field), **Mark as wrong…**, **Withdraw my confirmation**, and **Accept…** or **Decline…** of a
  proposed revision; `loom review confirm`, `correct`, `reject`, `withdraw`, `accept` and `decline`;
  `loom call decision.review`. Not served over MCP: only a person reviews a decision.

## Related

- [Runs](runs.md): the run ledger decisions credit through.
- [Plans and handoffs with Loom](plans-and-handoffs.md): tasks beside the working-memory note and session briefs.
- [Namespaces and sharing](namespaces-and-sharing.md): owner namespaces and grants.
- [Tokens and grants](../guides/tokens-and-grants.md): service-account subjects for `posters`.
- [Headless bots](../guides/headless-bots.md).
- [The dashboard](dashboard.md): the Tasks board and the Policies page.
- [Security architecture](../architecture/security.md): where the policy gate sits.
