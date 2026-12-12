# Repository groups

A repository group is a named set of 2 to 16 code namespaces of one org, stored in `loom.code_repo_groups`. This page describes the table, how an edit is serialized, the cache readers use, why a group shows a caller nothing it could not already list, how a read runs on a group's members, the rolling-upgrade rule and the erasure classification. What a group is from the caller's side, the commands and the refusals are in [repository groups](../features/code-index/repository-groups.md).

## The table

`loom.code_repo_groups` (`schemas/migrations/202_code_repo_groups.sql`) holds one row per `(org, repo_group)` version:

| Column                     | Holds                                                                       |
| -------------------------- | --------------------------------------------------------------------------- |
| `org`, `repo_group`        | the key, `ORDER BY (org, repo_group)`                                       |
| `members`                  | the member namespaces, in the order the maintainer gave them                |
| `description`              | at most 280 characters                                                      |
| `created_at`, `updated_at` | the first write of the live group, and this version's                       |
| `is_deleted`               | 1 on the version a delete writes                                            |
| `version`                  | server nanoseconds, `max(now, stored + 1)`: the `ReplacingMergeTree` column |

Every write carries every column, and a delete is a version with `is_deleted = 1`, so a `FINAL` read of the key answers the newest version, a deleted one included. A group created again under a deleted name continues its versions, so a client holding the old version cannot replace the new group with it.

The table has no `namespace` column. When a repository is removed, `code_tables_keyed_by_namespace` (`server/code/app/index/retire.py`) purges every `loom.code_*` table that carries both `org` and `namespace`; a group that names the removed namespace must stay, because the maintainers chose its members and may add the repository again. Readers skip a member that is no longer indexed and count it in `not_indexed`.

An org holds at most 200 live groups. Every read leads with `org`, so an org's list is one short key range.

## An edit

ClickHouse has no compare-and-set, so `code.repo_group.set` and `code.repo_group.delete` (`server/code/app/repo_groups.py`) run under a lease on the group's name, `code.repo_group/<org>/<name>` (`server.core.leases.holding`, a 30-second TTL and a 5-second wait). Under it an edit:

1. reads the stored row with `select_sequential_consistency`, so it sees another replica's last write;
2. checks `if_version` against the live version (409 `PRECONDITION_FAILED` with `current_version`, 0 when no live group has the name);
3. checks that the caller is admin on every member, the stored ones and the ones sent (`row_in_scope`, all at once; a check that cannot decide refuses);
4. checks that every member sent is an indexed code namespace of the org, and that a create stays within the org's 200 groups;
5. inserts the next version, with the deduplication token `code.repo_group:<org>:<name>:<base version>`.

Of two edits that read one version, the second waits on the lease, reads the first one's row and answers 409. An edit that waits longer than 5 seconds answers 503 `OVERLOADED`. The deduplication token (the table keeps `non_replicated_deduplication_window = 1000`) makes an insert whose lease ran out land at most once per base version.

The admin check runs before the indexed check, so only a caller who maintains every name sent learns which of them are not indexed, and that caller could list them anyway. A refusal names a refused member that `code.repos` lists to the caller, and every member the caller typed, with the same words whether that member is hidden, unknown or visible; the other refused members are counted.

## The cache

`code.repo_group.list`, the `groups` field of `code.repos` and `code.index_status`, and every read that resolves a group (`server/code/app/groups.py`) read an org's group list from the process cache `code.repo_groups` (30 seconds, 256 orgs). An edit drops the org's entry on the replica that made it; another replica shows the edit within 30 seconds. Only the membership is cached: each call decides afresh which members its caller reads.

## Isolation

A group adds no read path to a namespace. Every decision about a member is the one `code.repos` already makes for the caller (`repos.listing_gates`): readable, request-only or hidden.

- `code.repo_group.list` answers a group only when the caller reads one of its members. It names the members the caller reads or may request, and counts the hidden ones, so the answer names no namespace `code.repos` would not list. A caller of another org gets `[]`, as for an org with no group, and so does a `namespace` filter on a namespace the caller does not read.
- `groups` on a `code.repos` row is stamped on readable rows only, and `code.index_status` answers only a caller who reads the namespace.
- A read that resolves a group (`groups.authorize`) answers a missing group and one whose members the caller reads none of with the same 404, so a read cannot probe group names. A group with a member the caller cannot read is refused with 403, naming the request-only members and counting the hidden ones. A gate that cannot decide raises: the path fails closed.
- An edit needs admin on every member, old and new: a maintainer of one repository cannot add it to a group of repositories it does not maintain, nor remove another maintainer's repository from one.

The transport checks the role alone (`skip_namespace_authz`, `deployment_scoped`), since a group names namespaces only its handlers can authorize.

## Reads across a group

`code.search`, and `code.grep` and `code.symbol` in presence mode, take `repo_group`. The handler resolves it with `groups.scope_of` before any other work:

1. `repo_group` with `namespaces` is refused (422).
2. `groups.authorize` decides every member (above); a refusal ends the request.
3. Only then is `namespace` checked: one the request named must be a member, and it leads. Checking it after authorization keeps the 422 from telling a caller who cannot use the group whether a namespace is a member.

The namespace the request named is kept as it was validated (`_NamedNamespace`, `server/code/api/models_common.py`). The transport fills an absent `namespace` with the code plane's default only after validation, and that default is not a member anyone chose, so it neither leads nor fails the membership check.

The members then run where an explicit `namespaces` list runs: `search_fanout.fan_out` interleaves the `code.search` rankings by rank, and `presence.run` answers one verdict per member. Neither authorizes the members again, and both take up to 16, where an explicit list stays capped at `code_search_fanout_max_namespaces` (8, the wire model's cap). Each member runs as the single-namespace op with `repo_group` cleared, so it keeps its memo and writes its own trace row. A group with one indexed member left is a single-namespace call on it.

Every fan-out, a group's or a list's, runs at most `code_search_fanout_max_namespaces` members at once behind a semaphore (`search_fanout.bounded`). A member's call is made only when it holds a slot, so a member cancelled while it waits leaves no call behind. The deadline, `code_search_fanout_timeout_ms`, covers the wait: a member still waiting or running is cancelled and disclosed, in `fanout.dropped` for a search and as `unknown` with reason `deadline` in a presence check. The member tasks are created inside `stops_when_cut()` (`server/core/ch.py`), so their reads are sent with `readonly = 2` and ClickHouse stops each one when the deadline cancels its task, instead of running it to the read deadline.

A group read notes the budget shape `group` (`server.observability.budget_shape`), priced at 3,500 ms for each of the three ops: the fan-out deadline plus the group's authorization. The span carries `group_members`; the group's name is in the request's arguments, never in a span attribute.

## Audit

`code.repo_group.set` and `code.repo_group.delete` write one `loom.audit_log` row each, filed under the group's smallest member: the org, the group, its sorted members, the members added and removed, whether it was created or deleted, and, for a set, the version it wrote. The description is recorded as a digest, never as text. The table itself holds no user identifier: who changed a group is in the audit log.

## Rolling upgrades

A build before the table neither reads nor writes it, and answers the three ops with the unknown-op error. Its `code.repos` and `code.index_status` rows carry no `groups` field, which a client reads as `[]`. It takes `repo_group` on `code.search`, `code.grep` and `code.symbol` as a field it does not know: it names it in `ignored_args` and answers for the request's `namespace` alone, the default one when unset. A rollback leaves the table in place, unread. The rule is [rule 214](rolling-upgrades.md#the-rules) of the rolling-upgrade rules.

## Erasure

The table holds group names, member namespaces and a short description: no memory content and no user identifier. The erasure census classifies it as `NO_MEMORY_CONTENT` (`server/erasure/store/census.py`), and a user erasure has nothing to remove from it.

## Invariants

- Every member of a stored group was admin-checked for the caller that wrote it, and every member it dropped too.
- A group answers a caller no namespace `code.repos` does not list to that caller.
- A version never goes back: `max(now, stored + 1)` over the newest stored version, a deleted one included.
- A namespace retire leaves every group in place.

## Source entry points

- `server/code/domain/repo_groups.py`: the limits, `normalise_members`, `member_diff`, `next_version`, `refusal_text`.
- `server/code/app/repo_groups.py`: the three handlers, the lease (`_claim`), `_check_version`, `_require_admin`, the audit subject.
- `server/code/app/groups.py`: the cache, `resolve`, `holding`, `holding_map`, `authorize`, `scope_of`.
- `server/code/app/search_fanout.py`: `fan_out` with `group`, `fanout_concurrency`, `bounded`, `run_all`.
- `server/code/app/presence.py`: `_scope`, `run` with `group`.
- `server/code/app/repos.py`: `listing_gates`, `_stamp_groups`.
- `server/code/store/repo_groups.py`: every statement on the table.

## Related

- [Repository groups](../features/code-index/repository-groups.md)
- [Code index architecture](code-index-architecture.md)
- [Storage layout](storage-layout.md)
