# Run coordination

A run's live state is what its client reports while the run works: the repository,
branch and head it works on, whether a turn is open, a prompt waiting on the person,
what it is doing and when it last did anything. `loom.run_state` holds it, one row a run
begun with `run.begin`. A run's checks are the test and lint commands it reported with
their results, one row a check id in `loom.run_checks`, kept as evidence. Readers of the
run's namespace read both with `run.get`, which computes a state label from them, and
with `run.active`, which lists many runs with theirs; nothing outside the namespace reads
them. This page describes the tables, the version rule every live-state write follows,
how a call names its run, how the state is computed, how checks are summed up and cover
requirements, how one read lists the runs of several namespaces, how a decision records the way
its answer came and whom it was for, the erasure of the rows and how two builds serve the
tables side by side. What a caller sends and reads is in
[live state](../features/runs.md#live-state), [checks](../features/runs.md#checks) and
[active runs](../features/runs.md#active-runs).

## Tables

| Table             | Holds                                                                                                         | Key                                  | Why this key                                                                                                              |
| ----------------- | ------------------------------------------------------------------------------------------------------------- | ------------------------------------ | ------------------------------------------------------------------------------------------------------------------------- |
| `loom.run_state`  | one row a run begun with `run.begin`: its repository, branch, task, turn, wait and what it is doing           | `(org, namespace, run_id)`           | `run.progress` and `run.get` read one run by the whole key; a read of the active runs of a few namespaces is a key prefix |
| `loom.run_checks` | one row a check a run reported: its name, command, result, summary, the requirement it covers and when it ran | `(org, namespace, run_id, check_id)` | every read is of one run's checks, a key prefix; the check id last, so a resent check replaces its own row                |

The table is a `ReplacingMergeTree(version)` (`schemas/migrations/233_run_state.sql`).
It has no partition: a partition on a time column would split the versions of one run,
whose `updated_at` moves with every report. Its granules hold 256 rows, not 8192: every
report and every begin reads one run by its whole key under `FINAL`, which reads one
granule of each part. Over 100,000 rows in five parts, a point read read 1,487 rows and
59 KB at 256 against 54,894 rows and 2.25 MB at 8192
(`bench/run_coordination_seed.py --point-reads`). Rows expire 30 days after their last write,
and no read relies on the expiry: a read of one run is a point read by its key, takes the
run's status from its run row, and leaves to `state_of` how recent its reports are. A bloom
index on `repo_id` lets a read across namespaces find the runs of one repository under
`FINAL`. Engine, TTL and erasure are listed with the other run tables in
[storage layout](storage-layout.md#runs-tasks-and-leases).

`loom.run_checks` is a `ReplacingMergeTree(version)` too
(`schemas/migrations/239_run_checks.sql`), partitioned by the month a check ran, with no
TTL: checks are evidence, kept until erasure. The server clamps `ran_at` to the 30 days
before it receives the check and the 5 minutes after (`check_ran_at`), so a client's
clock never creates a partition of its own and one call of 50 checks writes to at most
three, the window's months. The versions of a derived id carry one `ran_at` and share a
partition; a client's id resent with another `ran_at`, or one the clamp replaced, can
span two, which `FINAL` still collapses, since it merges across partitions.

Its granules hold 1,024 rows. A read of one run's checks (the limit's count on every
report, `run.get`'s rows) reads about one granule in each part that holds the run's key
range, and partitions never merge with each other, so what it reads grows with the
months the table keeps: about the parts times the granularity. Over 2,000,000 checks in
14 monthly partitions (`bench/run_coordination_seed.py --table run_checks --days 395`),
the count read 352,075 rows and 5.36 MB at 8,192 (36 parts), 60,039 rows and 867 KB at
1,024 (48 parts) and 12,348 rows and 93 KB at 256 (49 parts), each in 11 to 12 ms. The
summaries of 5,000 runs took 137 ms a slice at 8,192, 177 ms at 1,024 and 537 ms at
256, which is why the table stops at 1,024.

`repo_id` is the 10-hex id a remote names (`repo_id_of` and `repo_tag` in
`server/code/domain/index/remote.py`), the id the coding plugins compute from the
`origin` remote. It exists whether or not the repository is in the code index; a run
that names only `owner/name` or a code namespace gets the id the code registry holds for
it (`server/tasks/app/repo_ref.py`, `resolve`), and a known id gets the registry's
`owner/name`. Both come only from a repository whose trunk code namespace the writer may
read (`readable_repo_namespace` in `server/code/app/repo_scope.py`): any other answers as
one the registry does not hold, so a reference never confirms that a restricted
repository exists or names its owner.

Small enumerations (`status`, `presence`, `waiting`) are `LowCardinality(String)` checked
by the wire models, not `Enum8`: a later value needs no `ALTER`, and a reader maps a
stored value it does not know to its safe default, `''` for `waiting` and `off` for
`presence` (`known_waiting` and `known_presence` in `server/tasks/domain/run_states.py`).
`client` is `LowCardinality(String)` too, and free-form: the begin's `environment`, else
its `consumer`, cut to 64 characters.

## Live state

Three writers write the row, each a whole row with every column:

- `run.begin` (`write_begin_state` in `server/tasks/app/run_progress.py`), concurrently
  with the run row's insert. It carries the reported fields of the stored row, so a
  retried begin does not reset a live run, and the first begin's principal stays the
  run's `actor`. Another writer whose begin reaches the run (a run filed under no user is
  any writer's to re-open) opens it again but sets none of its state: the repository,
  branch, commits, task, client and `presence` stay as the run's person left them, as a
  report from that writer would be refused. A begin that opens a new run row reads no
  state row: none belongs to it, and its clock version stands above any row an erased
  run left behind. A failed write fails the begin: the begin is idempotent and its
  clients send it again, while a begin that answered success without the row would leave
  the run without its repository and presence choice for its whole life. A begin that
  sends no `presence` keeps the stored choice, so a retry never turns presence on, and a
  run no begin chose for stores `off`: a client that never asked its person, such as a
  coding-agent plugin without the presence notice, publishes nothing. The Python SDK's
  `RunClient.begin` and `RunScope` send `on` unless told otherwise. A begin sets the
  repository only while the run has no repository id, as a report does: a reference
  that resolves to less, such as an `owner/name` while the code registry cannot be
  read, never erases a known one.
- `run.progress` (`handle_run_progress`): the reported fields over the stored row
  (`merge_progress` in `server/tasks/domain/run_states.py`), accepted on an active run
  from the run's own person in any of their spellings, or from any writer for a service
  run (`state_writer_ok`). A report that carries checks and no state field, from the
  run's own person on an active run, writes the stored row with only `last_activity_at`
  moved, one version up (`touched`): a check is activity, not a live signal. From any
  other writer, a CI job's token among them, it writes no state row.
- The close (`write_close_state`), called by `run.complete` and by the idle close of
  `server/tasks/app/run.py` (`_complete`): the closed status, no open turn and no wait.
  The idle close leaves a row written inside the idle window it judged the run in: a
  begin or a report that landed after the sweep read the run row keeps the run's state
  open. A failed write is noted (`run_state: close_unwritten`) and the close stands: by
  then the close has credited the run's usage, which a retry would count again, and
  every reader takes the status from the run row.

An MCP session's run and a curator's (`is_reserved_run_id` in
`server/tasks/domain/session_runs.py`) get no row.

A begin or a report that names a Loom task id (a UUID) also stores the task's inbox in
`task_inbox` when the writer may read the task (`task_inbox_of`), so a later read of the
task is a read by its whole key `(org, inbox, task_id)`. A begin or a report reads the
task only when the run's `task_id` changes, never on a retry or a poll. A begin reads
it, and resolves a repository the run does not have yet, concurrently, after the stored
row and outside its sequential scope; a begin that opens a new run row reads no stored
row, so it starts them at once. Any other `task_id` stores `''`.

Free text is cleaned before it is stored: `clean` in `server/tasks/domain/run_text.py`
drops control characters, replaces every credential-shaped span with `[redacted]`
(`mask_high` in `server/memory/domain/sensitivity.py`) and then cuts to the field's
limit, so a cut never leaves half a credential. `masked` in `server/tasks/app/run_text.py`
then stores a text (`doing`, `last_action`) that a blacklist pattern of the namespace
matches as `''`, counts the hit and names the field in the answer's `skipped`. The names a
run reports (`branch`, `task_id`, and the `owner/name` a repository reference spells) go
through `clean` alone: an emptied branch or task would leave a run nobody can place. The
run row's own texts go through `masked_texts`, which stores them as `masked` does and
names nothing: each requirement's text a `run.begin` sends, the `done` and `dropped`
texts of a `run.complete` summary, and the items a session brief adds to the summary
(`_begin_texts`, `_close_summary` and `fill_summary_from_brief` in
`server/tasks/app/run.py`); a `dropped` item so emptied is left out.

### The version rule

Every write reads the row it builds on under `own_write_reads()` (`server/core/ch.py`)
and inserts with an explicit version (`insert_state` in
`server/tasks/store/run_state.py` refuses a row without one, since the column's default
is ClickHouse's own clock). A begin that opens a new run row has no row to build on and
reads none:

| Writer                              | Version                                                 |
| ----------------------------------- | ------------------------------------------------------- |
| `run.begin`                         | `max(clock_ns, stored.version + 2 + MAX_SIGNAL_GAP)`    |
| `run.complete`                      | `max(clock_ns, stored.version + 2 + MAX_SIGNAL_GAP)`    |
| the idle close                      | `stored.version + 1`, from the `run_state` row it read  |
| `run.progress`                      | `stored.version + 1 + gap`, the gap `<= MAX_SIGNAL_GAP` |
| `run.progress` on a run with no row | `1`, over a seeded row at 0 with no signal              |

A read that a write is based on must be sequentially consistent: a plain read after a
write can land on a replica that has not fetched the newest part, and a version computed
from the older row is not above the stored one, so `FINAL` would drop the write without
an error. The scope costs two Keeper transactions a point read on a replicated table
(`ProfileEvents['ZooKeeperTransactions']` of the statement in `system.query_log`), so a
report makes four.

`run.progress` draws a rate-limit bucket of its own (`run.progress` in
`server/core/ratelimit.py`): by default 50 reports a second for a namespace and 150 for
an org, so reports never spend the `default` bucket a run's begin and close draw from.
A report costs ClickHouse about 16 ms of CPU, 15 of them the two `FINAL` point reads
(8 ms the live state's, 7 the run row's). On one 32-core host running ClickHouse with every
table replicated and its own Keeper, the server and the load, 250 reports a second
answered at p99 361 ms. At 500 a second ClickHouse took about 18 of the cores, its
statements slowed from p50 17 ms to 72 ms, and the server answered 503 `OVERLOADED` as its
connection pool ran out (`bench/run_coordination_seed.py --progress-rate`): that rate needs
ClickHouse CPU beyond such a host, which a second server on it does not add.

A begin or a client's close takes one version above the most a report computed from the
row it read, or from an older one, can take (`lifecycle_version` in
`server/tasks/domain/run_states.py`), so under `FINAL` the lifecycle row stands whatever
the insert order: a late report cannot open a closed run again or close an open one. The
clock alone would not give this: a re-begin carries the run's stored `signal_seq`, so
the first report after a re-begin of a run idle for a week moves its version the week's
gap, about 0.6 seconds of the nanosecond clock, past the begin's, and a close within that
time would sit below the report. Lifecycle writes more than the cap apart, about 2.6
seconds, take the clock.

`turn_open` and `waiting` follow the client's `signal_seq`, not the arrival order. The
client stamps each turn or wait change with a number that grows within the run
(milliseconds since the epoch); a value with an older `signal_seq` than the stored one is
not applied, and the stored `signal_seq` is the larger of the two. The gap
(`signal_gap`) is the growth of the stored `signal_seq`, capped at 30 days, the table's
TTL: two reports computed from the same row then take different versions, and the newer
signal wins under `FINAL`. The last tool of a turn and the turn's end race this way: the
tool's report stamped 99 and the reply's stamped 100 leave the turn closed in either
order, also when the session resumes after a night idle. Two reports whose signals are
both 30 days or more past the stored one both take the cap and tie. The cap also bounds
how far a report reaches past the row it read, which a begin or a client's close stands
above. Two reports with the same signal, or none, tie as well: the one inserted last
stands and the other's fields are lost. A client that stamps each turn or wait value
with a new signal, as the Python SDK's run scope does, loses only a `doing` or
`last_action` that way and sends it again with the next report; a turn or wait value
sent without a signal applies in arrival order.

Before the run's first signal is stored there is no stored `signal_seq` to grow from, so
the gap is 0: two reports computed from that row take one version, and the one inserted
last stands whatever its signal, its turn and wait values with it. A client therefore
sends its first turn or wait report alone and sends the next once it has answered. The
Python SDK's run scope does: `RunScope.progress` waits for the report the scope sent on
entry while that report is in flight.

### Status comes from the run row

`run_state.status` is copied from the `agent_runs` row the writer read, and every read
takes the status of the run row, never the copy: a build that predates the table closes
runs without writing it. A run row with no live-state row (begun by such a build, or
before the migration) gets one from its first `run.progress`
(`_seed` in `server/tasks/app/run_progress.py`): `presence` `off`, since the run's client
never chose, the run's `environment` as its client, and the caller's principal as its
`actor`, since the run row holds none. The first writer of the namespace that reports
the run's state owns it from then on. The seeded row starts at version 0 with no
signal, since the run row read carries neither, so the report writes it at 1 (the gap is
0 before a run's first signal): any begin or close takes the clock and stands above it.

## How a call names its run

`run.progress` acts on the run its `run_id` names in the call's namespace (`resolve_run`
in `server/tasks/app/run_resolve.py`). A `run_id` of `-` or blank is refused (422): the
`X-Loom-Run-Id` header labels a call's ledger rows and never names the run a report
writes. The run row is read with sequential consistency, so a run begun a moment ago on
another replica is found, and the live-state row is read beside it under the same scope.

A run id is an address, and every run the caller cannot reach answers 404 with one
message, never 403, so an answer never confirms that such a run exists:

- no run of that id in the call's namespace (the transport admitted the caller there as
  a writer, so a run of another namespace is one of these);
- a run outside a narrowed token's read scope (`_run_in_scope` in
  `server/tasks/app/run.py`);
- an MCP session's run or a curator's (`is_reserved_run_id`), which the server opens
  and which has no live state; their ids are refused before any read
  (`refuse_reserved`).

## States

`state_of` in `server/tasks/domain/run_states.py` computes the label, its reason and
since when, at read time; it is never stored. The first rule that holds wins:

| Rule                                                                               | State, reason                       | Since                                    |
| ---------------------------------------------------------------------------------- | ----------------------------------- | ---------------------------------------- |
| the run row is `completed`, `failed` or `cancelled`                                | that status, twice                  | the close                                |
| the run has an open question                                                       | `waiting_on_person`, `question`     | the oldest open question                 |
| the run's task is blocked on a person                                              | `waiting_on_person`, `task_blocked` | when it was blocked                      |
| `waiting` is `permission` or `asked_in_session`                                    | `waiting_on_person`, that wait      | when the wait started                    |
| the run never reported (`live_signal_at` null)                                     | `unknown`, `no_live_signal`         | the run's start                          |
| one check name's latest `settings.run_stuck_fail_streak` results failed or errored | `stuck`, `repeated_failure`         | that streak's first failure              |
| `turn_open` is false                                                               | `waiting_on_person`, `turn_ended`   | the turn's end                           |
| `turn_open` is true and nothing was reported for `settings.run_stuck_idle_seconds` | `stuck`, `idle`                     | when that window passed                  |
| otherwise                                                                          | `working`, `''`                     | the last turn change or the first report |

`run.get` (`state_view`) and `run.active` pass the run's check summaries and no waits,
so the question and blocked task rules never match there. A null `turn_open` (a client that cannot
tell when a turn ends) never reads `turn_ended` or `idle`, and a run that never reported
reads `unknown` however old it is, never `stuck`. Either setting at 0 turns its rule off.
The flag is advisory: Loom never stops, reassigns or messages a run.

## Checks and coverage

A call's checks go through three steps in `server/tasks/app/run_progress.py`.
`check_drafts` keeps one check an id, the last copy a call sends, with its texts through
`clean` and `ran_at` clamped. A check sent without an id gets `derived_check_id`: the
first 32 hex digits of the SHA-256 of its run id, cleaned name, cleaned command and
`ran_at`. The cleaned command, so the id never hashes a credential span, and not the
blacklist's verdict, which a pattern added before a resend would change.
`admit_checks` judges the limit on those ids alone. `check_rows` then builds the rows of
an admitted call: the run's identity tuple from its `agent_runs` row, the writer's
`label_actor()` as `actor`, a `source_class` from `source_class_for` with the default
its `source` names (`observed` for `hook`, `asserted` for `agent`, `external` for
`ci`), and `command` and `summary` stored empty when a blacklist pattern of the
namespace matches them (`run_text.blacklisted`), each so emptied named in `run.progress`'s
`skipped` as `checks[<i>].<field>: blacklisted`. `run.complete` has no `skipped` and
names none, as for its summary's texts. Every row of a call takes one nanosecond
version.

`source` picks the class as a memory write's `source_trace` does: the request names the
path a check came through, and the server maps the path to a class, so `hook` stores
`observed`, a class no request may declare by name. That lifts no check above what its
writer could store already. `observe.record`, the hook endpoint, stores `observed` rows
for any writer of the namespace. `observed` and `asserted` stand alike
(`CLASS_STANDING` in `server/memory/domain/standing.py`), so `hook` gains nothing over
`agent`, and `external` is a downgrade any request may declare. No reader ranks or
admits a check by its class, and `source`, which `run.get` answers, stays the client's
claim.

The limit is read before any write, under `own_write_reads()`, so a check stored a
moment ago on another replica counts. `counts` in `server/tasks/store/run_checks.py`
reads the run's distinct ids and how many of the call's it holds in one statement over
the run's key prefix, `uniqExact(check_id)` and
`uniqExactIf(check_id, check_id IN {ids})`. It needs no `FINAL`: the count of distinct
key values is exact over unmerged versions. `run.progress` reads it beside the run row
and the state row; `run.complete` after the run row, only when the close carries
checks. When the ids the run lacks would take it past 2,000, the call refuses with 409
`RUN_CHECKS_LIMIT` (`RunChecksLimitError` in `server/core/errors.py`, which carries
`held`) and writes nothing; a call refused so checks no text against the blacklist.
Nothing orders two calls on one run, so calls that land together are each judged
without the other's ids and can pass 2,000 by their own checks, at most 50 a call: the
limit bounds how far one run grows, which needs no lock held from the read to the
insert across server processes. `run.progress` then inserts the checks and its
state row concurrently, in one task group whose first error it raises as is.
`run.complete` admits and inserts the checks before the close writes anything or counts
any usage, so a refused close or a failed insert closes nothing, and a close that fails
after them leaves checks that a retry with the same ids replaces. Both inserts use
`batched_insert_settings()` and are answered once written. `run.get` reads the checks
without sequential consistency, so one served by another replica can miss them until
that replica fetches the part.

The table is keyed by the check id, not written with an insert deduplication token,
because a coding plugin sends a session's checks again when the session ends, hours
after each was first reported and past any deduplication window: a key replaces the
resent row whenever it lands.

`summaries` is the one statement that sums up checks; every reader of several runs calls
it with their `(namespace, run_id)` pairs, which `query_all_sliced` binds a slice at a
time. It groups by run and check name, so a slice never splits a row, and answers
`max(ran_at)`, the count of every `fail` and `error`, the newest failure
(`maxIf`), the requirement ids named, and the newest pass of each requirement
(`maxMapIf`). It folds the streaks in SQL from the name's 50 newest results
(`groupArraySorted`) with `skipped` ones removed, so no result array leaves ClickHouse:
`latest_result`, `streak_n` (results equal to the latest, from the newest),
`failing_n` (results that failed or errored, from the newest) and when that failing
streak started. `check_summaries` in `server/tasks/domain/run_states.py` maps each row
to a `CheckSummary` and reads the epoch `maxIf` answers over no row as none.
`tests/unit/test_run_checks_store.py` checks the statement against a pure reference over
200 generated result sequences.

`coverage` marks a requirement covered when some check name's newest pass naming it is
later than that name's newest failure: a check naming it passed and no later check of
the same name failed or errored. `recent` reads the run's newest 200 checks for
`run.get`'s `check_runs`.

## The fleet read

`run.active` (`handle_run_active` in `server/tasks/app/run_active.py`) lists the runs of
the caller's namespace and of each named namespace that `readable_subset` admits, a name
it does not admit left out rather than refused. Three statements answer it, none of
which reads `loom.agent_events`:

1. `namespace_states` in `server/tasks/store/run_state.py` reads `loom.run_state FINAL`
   by the sort-key prefix `(org, namespace)`, newest activity first, at most
   `FLEET_ROWS` (5,000) rows and one more that sets `truncated`. The server's reserved
   ids (`mcp-` with 40 hex digits, `cur-` and `curq-` with 10 digits, the shapes
   `is_reserved_run_id` matches, written in SQL as `SESSION_RUN_ID_SQL` and
   `NOT_A_CURATOR_ROW`) are dropped in `PREWHERE`, before `FINAL`, which is exact since
   `run_id` is in the key.
   Status, close time, task, client, actor and repository are mutable, so their
   predicates sit in `WHERE`, after `FINAL`: a run closed over an older active row is
   not read as active, and one begun again is, and the read covers the closed rows the
   table keeps for 30 days as well as the active ones. Over 100,000 rows of 20
   namespaces, 5,000 of them active, one read of every namespace read 126,535 rows in
   392 of 470 granules, with a p99 of 110 ms and 70 MB at most
   (`bench/run_coordination_seed.py --fleet-reads`). Each optional filter is a fixed
   fragment over its own parameter, kept only when the call sends a value.
2. `run_heads` in `server/tasks/store/runs.py` reads the run rows of those pairs, a
   slice at a time, four slices at once, with `ACTIVE_HEAD_COLUMNS`: the status (the
   truth, since a build that predates live state closes the run row alone), the start,
   the first 200 characters of the goal and the working directory the metadata names,
   but not the summary and requirements, which a listed run never shows. A pair with no
   run row was erased and is not listed.
3. `run_checks.summaries` reads the check summaries, alongside the run rows, of the
   pairs whose state or row needs them: those that reported live state and those
   whose live-state row is closed. An active run that never reported reads `unknown`
   whatever its checks.

Python then computes each state with `state_of`, keeps the runs that are active by
their run row or closed within the call's window, applies the `states` filter, and
sorts: the caller's own runs (`own`, the run's `actor` among `own_actor_spellings`)
first, then `STATE_ORDER` (waiting on a person, stuck, working, unknown, closed), each
newest activity first. Only the runs that the cut to `limit` keeps are built into
answers. Only own rows carry `cwd`. `mine` with no spelling, or `repos`
that resolve to no id, match no run and send no statement. Closed runs are listed for
at most a day (`CLOSED_WITHIN_ANY`), or 30 days for one task's.

## Answer provenance

A decision's record says how its answer reached Loom and whom it was for, in three
optional fields of the built-in `decision` schema (`SCHEMA_FIELDS` in
`server/memory/domain/decision_schema.py`): `answered_via`, `addressed_to` and
`question_id`. The server sets them; a request body never does. `record_provenance` in
`server/memory/app/answer_provenance.py` decides them for `decision.record`:

- The transport comes first (`transport_override`): an MCP call stores `mcp`, and a call
  whose consumer is `loom-cli-agent` stores `agent_http`, whatever the body says.
- A body may claim `in_session` only, and only for a run of the caller's own person.
  `run_person` in `server/tasks/app/run_resolve.py` reads the run's live-state `actor`
  with sequential consistency, so a run begun a moment ago on another replica is found.
  The claim holds when that actor is a person (`human:`) and equals the caller's
  `label_actor()`, both folded. The record is then addressed to that person, and its
  `decision_maker` is the token's principal (`writer_actor()`), which the check has just
  shown to be the run's person, whatever name the body gives. A run with no live-state
  row vouches for no one; a service account's run is any writer's to report on
  (`state_writer_ok`), so it vouches for no person either; and without sign-in every
  caller is `-`.
- Any other value, and `in_session` on a run that does not vouch, stores `''` and is
  named in `ignored_args`. `addressed_to` and `question_id` are not request fields.
- A handler that proved the answer itself passes its `DecisionProvenance`
  (`server/memory/domain/decision_provenance.py`) to `handle_decision_record`. The
  decision extractor passes an empty one, so a pass started over MCP stores no `mcp`.

`answered_via` is declared provenance and never authorization: no access check reads it.
`PERSON_ANSWERED` names the values that mean a person answered, and a reader maps a value
it does not know to `''` (`known_answered_via`), so a value a later build writes reads
as unknown here. `decision.outcome` rewrites the record from the stored one, so it keeps
the provenance the record holds and sets none of its own.

The fields live in the decision's record, so a namespace erasure removes them with it. A
user erasure matches records by `user_id`, and a decision recorded with the default
`user_id` `-` is a team decision: after its person's user erasure it keeps
`addressed_to` and `decision_maker` naming them, as `decision_maker` does on every team
decision.

The record plane refuses a field its schema does not declare
(`server/memory/domain/record_values.py`), and `record_fields` writes every
`SCHEMA_FIELDS` name. `_write_decision` in `server/memory/app/decision.py`, the one
record writer behind `decision.record` and `decision.outcome`, therefore calls
`ensure_schema` first. A namespace with no `decision` schema registers it whole; an
active schema gains the fields it lacks through `add_schema_fields`
(`server/memory/app/records.py`), which inserts optional field rows under the same
`schema_id` and refuses a required or identity field, since a build that predates a
field writes records without it. The schema is never registered again to add them: a
re-registration mints a new `schema_id` that replaces the old one, and until its field
rows land a record write reads a schema with no fields. Two writes that evolve one schema
at once insert the same `(org, namespace, schema_id, field_name)` keys, which the table's
merge folds into one. A schema found complete is not read again for ten minutes in that
process (`memory.decision_schema_fields`). The evolution's reads and the record write's
validation run under `own_write_reads()`, so a write validates against field rows that
another process inserted a moment before.

`decision.precedents` reads the call's namespace and each of `namespaces` that
`readable_namespaces` admits, refusing with 403 at the first it does not. It runs the
per-namespace search for each at once, merges the rows by similarity and cuts them to
`top_k` in all, and a call that reads more than one namespace is priced by the
`namespaces` budget shape. Under the Postgres authority the searches count on one scan
slot claim (`scan_slots.counting`), as one search does. Each row carries its `namespace` and the `record_id` of the
record version it reads.

## Erasure

The rows carry the run's identity tuple, copied from its `agent_runs` row. A live-state
row carries the run's person in `actor`, and a check the principal that reported it: the
run's person, or a CI job's token. The step `run_ledger.delete`
(`server/erasure/store/steps_ledgers.py`, over `_RUN_LEDGER_TABLES`) deletes the rows of
both tables in each scope:

- **Namespace:** every row of the namespace.
- **User:** `CODE_CALLER` (`server/erasure/store/predicates.py`): the rows filed under the
  user id or whose `actor` is one of the user's spellings. A coding plugin's run carries
  `user_id` `-`, so the `actor` arm is what finds a person's runs. The census predicates
  bound it in time, so a person who keeps running agents still passes the residue
  census: `RUN_STATE_CALLER_UP_TO` by `updated_at`, and `RUN_ROW_CALLER_UP_TO` by the
  `recorded_at` of a check. A check a CI job reported on a person's run carries the
  job's principal, so the person's user erasure reaches it only when the run is filed
  under their user id. A coding plugin's run is filed under none: the erasure of its
  session and of its namespace find such a check.
- **Session:** the rows of the session (`SESSION_TABLES` in
  `server/erasure/domain/scopes.py`).

The deletes are lightweight (`LIGHTWEIGHT_PURGE_TABLES` in
`server/erasure/store/mutations.py`): a person's rows sit among every other run's.

## Rolling upgrades

- [A run's live state is written by N only](rolling-upgrades.md#the-rules)
- [Checks are recorded by N only](rolling-upgrades.md#the-rules)
- [The fleet read is served by N only](rolling-upgrades.md#the-rules)
- [Decision provenance is stored by N only](rolling-upgrades.md#the-rules): an outcome
  the previous build records rewrites the record without the provenance fields.

## Invariants

- A run's free text (`doing`, `last_action`) is read only by readers of the run's
  namespace, through `run.get` and `run.active`.
- A run in a namespace the caller cannot read, outside a narrowed token's scope, or
  opened by the server itself answers as missing (404), never 403.
- Every `run_state` write reads the row it builds on under `own_write_reads()` and takes
  its version by the version rule; no write takes the column's default.
- No run coordination statement reads `loom.agent_events`.
- Every read of `loom.run_state` filters a sort-key prefix under `FINAL` and carries a
  `LIMIT`; a list of `(namespace, run_id)` pairs is bound a slice at a time
  (`query_all_sliced` in `server/core/repo_base.py`).
- Every free-text field (`doing`, `last_action`, a requirement's text, a summary's texts,
  a check's command and summary) is bounded on the wire, masked on the server and
  checked against the namespace's blacklist; every name a run reports (`branch`,
  `task_id`, a repository's `owner/name`, a check's name and subagent) is bounded and
  masked.
- A call's checks are counted against the run's limit, under `own_write_reads()`,
  before anything of the call is written.
- A repository reference resolves through the code registry only for a repository the
  writer may read.

## Source entry points

- `schemas/migrations/233_run_state.sql`, `schemas/migrations/239_run_checks.sql` — the
  tables.
- `server/tasks/store/run_checks.py` — `counts`, `insert_checks`, `recent`,
  `summaries`.
- `server/tasks/store/run_state.py` — `fetch_state`, `states_of`, `namespace_states`,
  `insert_state`.
- `server/tasks/domain/run_states.py` — `state_of`, `STATE_ORDER`, `merge_progress`,
  `signal_gap`, `state_writer_ok`, `touched`, `check_ran_at`, `derived_check_id`,
  `check_summaries`, `coverage`.
- `server/tasks/app/run_progress.py` — `handle_run_progress`, `write_begin_state`,
  `write_close_state`, `state_view`, `state_facts`, `summary_views`, `task_inbox_of`,
  `check_drafts`, `admit_checks`, `check_rows`, `close_checks`, `run_story`.
- `server/tasks/app/run_active.py` — `handle_run_active`, the fleet read.
- `server/tasks/app/run_resolve.py` — `resolve_run`, the run a call acts on; `run_person`,
  the person of a run.
- `server/memory/domain/decision_provenance.py` — `ANSWERED_VIA`, `PERSON_ANSWERED`,
  `DecisionProvenance`.
- `server/memory/app/answer_provenance.py` — `transport_override`, `record_provenance`.
- `server/memory/app/decision.py` — `ensure_schema`, `handle_decision_record`,
  `handle_decision_precedents`; `server/memory/app/records.py` — `add_schema_fields`.
- `server/tasks/domain/repo_ref.py`, `server/tasks/app/repo_ref.py` — the repository
  reference.
- `server/tasks/domain/run_text.py`, `server/tasks/app/run_text.py` — `clean`, `masked`,
  `masked_texts`.
- `server/erasure/store/steps_ledgers.py` — `delete_run_ledger_by_namespace`,
  `delete_run_ledger_by_user`, `delete_run_ledger_by_session`.

## Related

- [Runs](../features/runs.md) — the run ledger from the caller's side, its
  [live state](../features/runs.md#live-state), its [checks](../features/runs.md#checks)
  and the [active runs](../features/runs.md#active-runs).
- [Tasks and decisions](../features/tasks-and-decisions.md)
- [Storage layout](storage-layout.md#runs-tasks-and-leases)
- [Rolling upgrades](rolling-upgrades.md)
- [Security](security.md)
