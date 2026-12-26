# Code index freshness

The index trails the repository: it indexes merged commits on a configured branch, pass
by pass, and each tier advances its own watermark. Check the answer's freshness metadata
when present and the relevant tier's status before relying on indexed code.

## The `as_of` block

Operations that return `as_of` expose the following freshness fields. Ordinary
`code.symbol` definitions do not include this block or a commit; inspect
`code.index_status` and verify the returned definition against the relevant source
revision instead.

| Field           | Meaning                                                                                                                                              |
| --------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------- |
| `commit`        | the fast tier's commit for this namespace (`git_head`), not every compiler tier's revision                                                           |
| `branch`        | the branch the namespace tracks                                                                                                                      |
| `indexed_at`    | when that commit landed                                                                                                                              |
| `lag_commits`   | first-parent commits between `commit` and the mirror's fetched tip; `-1` unknown                                                                     |
| `stale`         | `lag_commits` > `LOOM_CODE_STALE_AFTER_COMMITS` (default 5), or the mirror fetch is overdue                                                          |
| `status`        | `fresh` (at the tip), `behind` (under the stale threshold), `stale`, `unknown` (lag `-1`)                                                            |
| `stale_reason`  | `mirror_not_fetched` when the lag is counted against a mirror that stopped fetching; `shipment_unfinished` for a shipped index (below)               |
| `fetched_at`    | with `stale_reason`: when the mirror last fetched                                                                                                    |
| `failing_tiers` | present while a tier is failing on the entry: `tier`, `kind`, `failing_since`, `failed_passes`, `fix`, and for a tier with a watermark `lag_commits` |

The block is cached for 30 seconds per namespace; a pass that moves `git_head`
invalidates it. It is fail-open: when freshness cannot be read, the block is empty and
the answer still returns. Treat an empty or absent `as_of` as unknown.

A failing tier's facts may trail the head even while `stale` is false:
with `failing_tiers` naming a compiler tier, treat compiler-grade answers (exact call
graphs, references) as possibly behind and read the code you rely on.

**Check freshness, not only the build state.** A namespace whose first build finished
can still be commits behind. When `as_of` is returned, inspect `stale`; without it,
inspect the relevant watermark through `code.index_status`. When freshness is stale or
unknown, read files you are about to edit from your checkout.

## An index another Loom instance ships

An entry whose `indexer` is `external` ([repositories](repositories.md)) is indexed
elsewhere and applied here one shipment at a time. A code call reads such an entry's
state twice, each read sequentially consistent: once before its first read of index rows
and once after its last. A fan-out or a repository group reads all such members in one
statement each time. The answer's freshness is built from the second read, and nothing
about such an entry is cached per process: not its `as_of` block, not its coverage note.

While a shipment is half applied, or when one was applied between the two reads, the
answer says so: an `as_of` block is `stale` with `stale_reason: shipment_unfinished`, a
presence verdict is `unknown` with that reason, and an answer built at one head refuses
with a retryable 503 of that reason. A fan-out's or a repository group's `as_of` is
marked so when any member's is. `commit` is the published head the second read names
(`""` before the first shipment ends). `lag_commits` is `-1` while that read shows a
shipment half applied; otherwise it is the lag the last shipment carried, and the
coverage note comes from the counts it published.

An answer built at one head, such as a one-path draft or a file bundle, is built again
when a shipment was applied during its build, starting from the state read after that
build. The rows the first build read are not served, so the block is judged from the
read the served build started from. A tree of drafts lists its modules at the call's
first read, so it is judged from that read: a shipment applied during the call marks it
stale.

When the first read shows a shipment applied less than
`LOOM_CH_READ_YOUR_WRITES_WINDOW_S` (default 20 s) ago, the call's reads of index rows
run sequentially consistent too, so a replica that has not fetched that shipment's rows
cannot serve them under a settled label. Past the window they are plain reads, on the
bound the memory plane's
[read-your-writes](../../architecture/clickhouse.md#read-your-writes) relies on; with the
window at 0 the label is as strong as the operator chose.

## The mirror's own age

The lag is counted against Loom's local mirror, so it reads 0 while the mirror has
stopped fetching. `stale` therefore also turns true when the fetch is overdue, and the
status ops report the mirror's age. Every pass that fetches records the time. An index
with no fetch on record (a backfill that nothing polls or refreshes) is overdue once its
`git_head` is older than the same limit; `clone_fetched_at` and `fetched_at` are then
empty.

- `code.index_status` (one namespace) and `code.repos` (every readable entry) return
  `clone_head`, `clone_fetched_at` and `fetch_overdue` (older than
  `LOOM_CODE_FETCH_STALE_AFTER_SECONDS`, default 3600). Beside them: `git_head`,
  `fast_tier_lag`, `scip_lag` / `scip_py_lag`, the `compiler_tiers` list,
  `last_refresh_at` and `chunks_total` / `chunks_embedded` / `embedding_coverage`.
- Both return `tier_health`: each tier's last recorded outcome (fetch, ingest, the
  compiler tiers and the weekly C++ full run), with the error kind, `failing_since`,
  `failed_passes`, the fix and `error_line`, the line of the error that says why, while
  it fails. A Go tier that left out modules whose dependencies it cannot fetch on this
  host reads `state: "unavailable"` (kind `dependency_unavailable`, `failing_since` when
  first noted, no pass count) with its fix: not failing, and not in
  `as_of.failing_tiers`.
- `code.repos` rows carry `searchable`: `embedding_coverage` has reached
  `LOOM_CODE_READY_EMBED_COVERAGE`.
- The chunk counts and coverage are republished by an ingest pass that indexed a
  commit, and by the first `code_embed_recovery` pass that finds no stub left in
  a namespace it wrote vectors to, whatever other namespaces still have to embed;
  a long backlog in one namespace shows at its end. A pass that scanned from zero
  (the first after a restart, then every
  `LOOM_CODE_EMBED_RECOVERY_FULL_SCAN_SECONDS`) also has recovery republish a
  namespace whose published counts or coverage trail its chunks.

`compiler_tiers` has one card per tier the entry runs (`producer`, `tool`, `label`,
`commit`, `lag`, `workers`). `code.index_status` answers compactly over MCP and whenever
`commit` is set; `brief: false` returns the full answer.

## Is one commit in every tier?

A reviewer of a merged PR needs every tier to hold that merge. `code.index_status` with
`commit=<sha>` answers in `commit_coverage`:

| Field                   | Meaning                                                                                                                                                                                                       |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ready`                 | true once the fast tier and every compiler tier the entry runs have reached the commit; a tier before its first run counts while `code_scip_apply` or a worker that runs this entry here can give it that run |
| `waiting_on`            | the compiler tiers that have not, once the fast tier has                                                                                                                                                      |
| `in_mirror`             | whether the mirror holds the commit inside the indexed head                                                                                                                                                   |
| `fast`, `tiers[]`       | per tier: `covered` (null until the fast tier reaches the commit) and `commits_since`                                                                                                                         |
| `commits_since`         | how far the fast tier has moved past the commit                                                                                                                                                               |
| `paths_changed_overlap` | with `paths=[…]`: which of those paths a later merge changed                                                                                                                                                  |

Paths in `paths_changed_overlap` differ in the index from the commit; read them from
your checkout.

A commit the fast tier has not reached answers as a commit the mirror does not hold:
`in_mirror` false, every `covered` null and one `waiting_on` entry that says so. A
namespace says nothing about a commit outside its indexed head
([the bound](history-and-prs.md#history-stays-inside-the-indexed-head)), so a poller
reads `ready` and nothing else until it turns true.

```python
st = await agent.code.index_status(namespace="code-myrepo", commit=merge_sha, paths=pr_files)
cov = st["commit_coverage"]
if not cov["ready"]:
    print("waiting on", cov["waiting_on"])
```

## Waiting for coverage without polling

`code.coverage.watch` posts an event on a task inbox once a commit is covered:

```bash
curl -fsS -X POST "$LOOM_BASE_URL/v1/code.coverage.watch" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org":"<org>","namespace":"code-myrepo","commit":"'"$MERGE_SHA"'","inbox":"<your-inbox>"}'
```

- `commit` is a full SHA, or an abbreviation of a commit the index has already
  reached; a commit still to come is named in full. `inbox` is a task
  inbox (`inbox.register`). The caller needs viewer on the code namespace and writer on
  the inbox's owner namespace.
- The `code_coverage_notify` worker (on by default, every
  `LOOM_CODE_COVERAGE_NOTIFY_INTERVAL_SECONDS`, 60) posts one `code.coverage.ready`
  event with `patch` `{namespace, commit, tiers: [{producer, label, watermark}]}`. It
  arrives through `/v1/task/watch?inbox=…`, `task.updates` and the inbox's signed
  webhook.
- An already-covered commit answers `ready=true`, `emitted=true` and posts the event in
  the same call.
- One event per (namespace, commit, inbox): its `task_id` is the answer's `event_id`, so
  a retry never posts twice. Deliveries of one event run one at a time under a lease on
  that id, so of two racing deliveries only the one that stored the event answers
  `emitted=true`. A `code.coverage.watch` that delivers in the same call and waits more
  than 10 s for another delivery answers 409 `PRECONDITION_FAILED`, and 503 when the
  lease store (Keeper) does not answer; retry either.
- `code.coverage.unwatch` (same fields) drops a pending watch; `removed: false` means
  none was live.
- Under the Postgres storage authority a watch still undelivered 30 days after it was
  last watched ends, since no tier will cover its commit by then; watching it again
  starts the 30 days over. A delivered watch is kept 3 days. Once a commit's ready
  event is posted, watching the same commit and inbox again does not post a second one.

The Python SDK has `agent.code.coverage_watch(commit, inbox, namespace=…)` and
`agent.code.coverage_unwatch(...)`. The inbox is described in
[tasks and decisions](../tasks-and-decisions.md#task-inbox).

## Pushing freshness from CI

The `code_ingest` poller is on by default (`LOOM_CODE_INGEST_ENABLED`): once a
repository is configured it fetches every `LOOM_CODE_INGEST_INTERVAL_SECONDS` (120) and
catches every merge. With no repository configured its pass ends at once: no git job, no
sandbox probe and no model call. To index a merge at once, call `code.refresh` from the
post-merge job with a writer token scoped to the code namespace:

```bash
curl -fsS -X POST "$LOOM_BASE_URL/v1/code.refresh" \
  -H "Authorization: Bearer $LOOM_CI_TOKEN" -H 'Content-Type: application/json' \
  -d '{"org":"<org>","namespace":"code-myrepo","expected_head":"'"$GITHUB_SHA"'"}'
```

- The pass covers only the addressed namespace, which must be a configured entry (404
  otherwise), and indexes its configured branch to the fetched tip.
- `expected_head` is only logged. `wait=true` blocks until the pass ends (up to
  `wait_timeout_seconds`, default 300); the answer carries `triggered`,
  `already_running`, `head_before` and `head_after`. In Postgres mode a call that finds
  the namespace's lease held, by the poller's pass (which may have fetched before the
  merge) or another replica's refresh, waits for it first, then runs its own pass; only
  triggers on one replica coalesce. When the lease store does not answer, a call with
  `wait=true` fails with 503 and can be sent again. On a ClickHouse-only deployment a
  call that finds another replica's refresh running answers `already_running`, as does
  one sent while `loom code backfill` or `loom code reconcile --heal` holds the lease; in
  Postgres mode such a call runs no pass when that run outlasts its wait. With the poller
  off, send the trigger again once the run ends: a push that landed during it stays
  unindexed until the next trigger.
- A pass that ran to its end is followed by a recheck of the
  [memories linked to the namespace's code](../../concepts/memory.md#memories-linked-to-code),
  so with `wait=true` their link state is that of `head_after` when the call returns. The
  recheck calls no model: a claim the `revise` policy has to judge stays due for the
  `memory_code_links` worker. A recheck that fails, that the link worker or another
  refresh is already running, or that the wait cuts short never fails the call; the
  worker's next pass finishes it.
- The call is best-effort; the poller heals a missed trigger.

As a GitHub Actions job, with `LOOM_BASE_URL` a repository variable and `LOOM_CI_TOKEN` a
repository secret:

```yaml
name: loom-refresh
on:
  push:
    branches: [main]
permissions: {}
jobs:
  refresh:
    runs-on: ubuntu-latest
    steps:
      - name: Index this push in Loom
        env:
          LOOM_BASE_URL: ${{ vars.LOOM_BASE_URL }}
          LOOM_CI_TOKEN: ${{ secrets.LOOM_CI_TOKEN }}
        run: |
          curl -fsS -X POST "$LOOM_BASE_URL/v1/code.refresh" \
            -H "Authorization: Bearer $LOOM_CI_TOKEN" -H 'Content-Type: application/json' \
            -d '{"org":"<org>","namespace":"code-myrepo","expected_head":"'"$GITHUB_SHA"'"}'
```

As a GitLab CI job, with both values as masked CI/CD variables:

```yaml
loom-refresh:
  stage: deploy
  image: curlimages/curl:latest
  rules:
    - if: $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
  script:
    - >-
      curl -fsS -X POST "$LOOM_BASE_URL/v1/code.refresh"
      -H "Authorization: Bearer $LOOM_CI_TOKEN" -H 'Content-Type: application/json'
      -d '{"org":"<org>","namespace":"code-myrepo","expected_head":"'"$CI_COMMIT_SHA"'"}'
```

### Trigger-only deployments

`LOOM_CODE_INGEST_ENABLED=false` switches the poller off: nothing fetches on a timer, and
`code.refresh` is the only thing that indexes a push. Every configured repository then
needs a CI job like the ones above. `/v1/health` reports `code_repos_untriggered` as an
error, with a count and no repository name, while a repository is configured, the poller
is off, the worker ledger holds no `code_ingest` pass from the last day and no
`code.refresh` was ever recorded for that repository (`last_refresh_at` in
`code.index_status`). A poller's pass counts whatever it did, so after the poller is
switched off the error can take a day to appear. The first `code.refresh` for the
repository clears it within `LOOM_CODE_REPOS_REFRESH_SECONDS`.

With the poller off no tier lag is counted, so `loom.code.tiers_behind` and
`loom.code.tiers_measured` export nothing: operators watch the `code_repos_untriggered`
error and `code.status` for one entry's lag; the lagging-tier runbook is in
[code index operations](../../operations/code-index-operations.md).

## Ask with your edited files

`code.symbol`, `code.outline`, `code.callers`, `code.callees`, `code.impact`,
`code.verify_citations` and `code.review_brief` take the files your checkout changed and
answer as your checkout has them. No pull request is needed.

| Field             | What to send                                                                                   |
| ----------------- | ---------------------------------------------------------------------------------------------- |
| `working_files`   | repository path -> the file's full text, for each edited or new file (at most 50)              |
| `working_deleted` | the paths the checkout no longer holds, a renamed file's old path included (at most 200)       |
| `working_diff`    | the unified diff of the same edits: its hunks say which functions changed; the brief needs one |

```bash
curl -fsS -X POST "$LOOM_BASE_URL/v1/code.callers" \
  -H "Authorization: Bearer $LOOM_TOKEN" -H 'Content-Type: application/json' \
  -d "$(jq -n --rawfile text pkg/app.py \
        '{namespace: "code-myrepo", name: "load", working_files: {"pkg/app.py": $text}}')"
```

The answer names what it did with them:

- `overlay: true`, with `overlay_head_sha` a `working:` label of what was sent. An answer
  without `overlay: true` is the index's alone.
- `overlay_changes`: each call the edits changed among the rows read, as `added`, `removed`,
  `moved` (it is at another line) or `unresolved` (it names a definition the edits remove),
  with its `line` and its indexed `was_line`. For `code.symbol` a row is also a definition
  of the name asked, for `code.outline` a declaration of the file (`callee` names it,
  `caller` is empty), and for `code.verify_citations` a citation, `moved` also when it
  resolves in another file, with line 0 when it cites a path, an error code or a
  registration string. `overlay_changes_more` counts the rows past 200.
- `overlay_changes_known: true` when the text was compared with the index. Without it, no
  `overlay_changes` does not mean that nothing changed. `code.callers`, `code.callees` and
  `code.impact` leave it out when the index rows of the edited files did not read, when no
  edited file was compared with them, as when each is in `overlay_unused`, or when the calls of
  a deleted file could not be listed as removed, which their `overlay_note` counts. A brief
  takes it and `overlay_changes` from its `code.impact` read, but its own `overlay_note` does
  not count such a deleted file. `code.verify_citations` leaves it out when a name was not
  looked for as a registration string: this host has no mirror, the search failed or used up
  its git calls or time, or the text cites more than eight such names. `code.symbol` and
  `code.outline` leave it out for a file in `overlay_unused`, for the end of a path that two
  files have, and when the index cannot say whether a definition is new, moved or gone: only
  the compiler's index has it, also beside another definition of its name, or it is a C or C++
  `main`, a `static` outside a class or a member of an unnamed namespace, and the index holds
  it for another file. A compiler's index that has not read a changed file again can cause
  this for its unchanged definitions. `code.symbol` with a `lead` block also leaves it out
  when that block's `code.callers` read leaves it out or does not answer; a deleted file
  whose calls could not be listed is one such case, and its answer has no `overlay_note`
  that counts such a file. The changes an answer does list still hold.
- `overlay_unused`: each file the answer read from the index after all, with the reason. The
  `lead` block of `code.symbol` can add a file whose definitions the answer took from the text
  but whose calls it did not.

| Reason       | The file                                                                                    |
| ------------ | ------------------------------------------------------------------------------------------- |
| `too_large`  | is over `LOOM_CODE_INGEST_MAX_FILE_BYTES`                                                   |
| `not_parsed` | did not parse, or the diff changes or renames it and its text was not sent                  |
| `language`   | is in a language the index reads no symbols, or for the call graph no calls, of             |
| `busy`       | was not read within the second a request gives its files; the work goes on for the next ask |
| `over_cap`   | is past the 50 files one request reads                                                      |

`code.symbol` gives a definition of a sent file the lines, the signature and the body of the
text, with tier `overlay`, and the `unit_id` its index row has. A name or a `path:line` is
looked up in the text too. When the edits removed the definition you ask for, the first of
`candidates` is the one that now stands in its place, such as the renamed function. The
`lead` block counts the callers the sent text has. History, tests, examples and uses
describe the indexed code. `code.outline` lists the declarations of the text.

`code.impact` with no symbol, `files` or `diff` answers for the edits themselves: it starts
from the first 200 files they change, and `overlay_note` counts the rest. A citation is
judged on the text sent: a line number is the line in your checkout, and a file in
`working_deleted` is an unknown path. When `working_diff` renames a file whose new
text was not sent, its old path is still answered from the index. A brief of edited files
is an open pull request's brief with no number, and it is built on each call.

The server reads the text for the one request and does not store or log it. The fields do
not go with `pr_number`, `merge_sha` or `at_commit`, which name a commit the server holds,
or with `presence`, which asks other namespaces.
Files of another repository are refused with 403 `WRONG_REPOSITORY`: a path outside the
prefixes the namespace indexes, or an `X-Loom-Repo` header that names another repository.
On a deployment that mirrors sources, a call with these fields needs
[session protection](../../architecture/document-sources.md#the-session-rule).

## Settings

| Setting                                      | Default | Effect                                                               |
| -------------------------------------------- | ------- | -------------------------------------------------------------------- |
| `LOOM_CODE_STALE_AFTER_COMMITS`              | 5       | commits behind before `as_of.stale` is true                          |
| `LOOM_CODE_FETCH_STALE_AFTER_SECONDS`        | 3600    | mirror age before `fetch_overdue` and `stale` (0 disables the check) |
| `LOOM_CODE_INGEST_ENABLED`                   | true    | the `code_ingest` poller; false leaves `code.refresh` as the trigger |
| `LOOM_CODE_INGEST_INTERVAL_SECONDS`          | 120     | how often `code_ingest` polls the mirror                             |
| `LOOM_CODE_READY_EMBED_COVERAGE`             | 0.95    | embedded share before `code.search` uses its vector leg              |
| `LOOM_CODE_COVERAGE_NOTIFY_INTERVAL_SECONDS` | 60      | how often coverage watches are checked                               |

## Limits

- Freshness is per branch namespace. A fix merged to `main` is not in a release-branch
  namespace until merged there; `code.grep mode=presence namespaces=[…]` checks several.
- Open pull requests and your working tree are never in the index; a request can send their
  files ([above](#ask-with-your-edited-files)).
- There is no push for "the index moved"; `code.coverage.watch` notifies per commit.

## Related

- [overview.md](overview.md): reading an answer, troubleshooting
- [operations.md](operations.md): the status ops
- [code index architecture](../../architecture/code-index-architecture.md): watermarks, reconciliation, the extractor stamp
