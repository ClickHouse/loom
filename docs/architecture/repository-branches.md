# Repositories with several branches

A repository indexed on several branches stores each branch's chunks separately and picks its trunk, the branch that links and repository-level memories resolve against, by branch name. This page describes how branches of one repository share chunk storage, and two contracts a repository-level feature needs next: a recorded primary branch and a home for repository-level memories. What a caller does with branches is in [repositories](../features/code-index/repositories.md); how files become chunks is in [code index architecture](code-index-architecture.md).

## Status

| Part                                                                                            | State                         |
| ----------------------------------------------------------------------------------------------- | ----------------------------- |
| One namespace per branch, the trunk by name, the reserved `crs-` form                           | In main                       |
| Shared chunk storage: `content_store`, `loom.code_chunk_members`, shared branches, pin, freeing | Part A, described for review  |
| A recorded primary branch, a repository memory home, moving memories                            | Part B, proposed, no code yet |

Part A describes the change that adds shared chunk storage. Part B shares no code with it and asks for review of the contracts only.

## What main does today

1. **A namespace per branch.** `code.repo.add_branch` registers one code entry for each branch. Every `loom.code_chunks` row is keyed by `(org, namespace)`, so a file that is the same on two branches is stored twice. A repository is the set of entries of one org whose `repo` string is equal (`repo_members` in `server/code/domain/index/repos.py`).
2. **The trunk is computed from names.** `repo_members` sorts a repository's entries by `_trunk_rank`: `master` and `main` (`TRUNK_BRANCHES`) tie at rank 0, a name that starts with a digit is rank 1, newest numbers first, and every other name is rank 2, by name. The first entry is the trunk. Nothing is stored: `trunk_namespace` (`server/code/app/memory_links.py`) derives it on each read. A repository whose default branch is `develop` and that has a branch `2.4` has `2.4` for its trunk.
3. **Memories have two homes.** A memory about a repository is an ordinary memory row tagged `repo:<id>`, or a row whose namespace is a code namespace of the repository (a lesson saved there). `code_namespace_for` (`server/memory/app/code_link_reads.py`) maps either to the trunk's namespace, and a memory's links are made against it. A link is served only while its `inputs_hash`, which includes the trunk's namespace, equals the hash of the memory as it is.
4. **Removing an entry erases its namespace.** `code.repo.remove` erases the entry's `code_*` rows and the memories whose namespace it is (`server/code/app/index/retire.py`). Links of memories that live elsewhere stay as rows and are hidden when the trunk has changed.
5. **A store name is reserved.** `crs-` and 24 hex digits (`is_store_name` in `server/core/naming.py`) is refused by the authorization gate for every request, with auth off too, and left out of org-wide reads and exports ([rolling upgrades](rolling-upgrades.md), rule 68). No build of main creates one.

## Part A: branches share chunk storage

A branch added to a repository costs the files that differ from a sibling, in indexing time and in storage. Reading the main line does not slow down however many branches exist, no answer mixes commits, and removing a branch never takes a chunk another branch reads.

### Shape

| Piece                                | Holds                                                                                                                                                 |
| ------------------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| The branch's namespace               | Its manifest, graph, grants, memories and trunk role. It never changes when a branch shares or is pinned.                                             |
| `content_store` on `loom.code_repos` | Where the branch's chunk rows are read: empty for rows in its own namespace, else the repository's store. It is a storage attribute and nothing else. |
| The store (`crs-<24 hex>`)           | The content of chunks that branches share, written once. Private by the reserved-name contract above; no memory is written there.                     |
| `loom.code_chunk_members`            | Per branch and chunk: its own `start_line`, `end_line`, `kind`, `doc_lines` and `indexed_commit`.                                                     |

The chunk rows of two branches that hold the same chunk differ in these per-branch fields only. Content, lexemes, symbol ids, description and vector are equal, so they are stored once and the member row carries the rest. Main keeps `loom.code_repos` on both authorities, mirrors it and tells every process of a change.

### Adding a branch

A new branch shares by default. `code.repo.add_branch` builds it from its nearest indexed sibling, from the `base` the caller names, or from the repository's reference branch set with `code.repo.set_reference`, and the build writes into the store the content rows it lacks and the member rows. Main's reconcile then indexes the rest through the one write function below. A branch with a restriction always has rows of its own. A shared branch is made only once every live server runs a build that reads it (`machines.require_fleet`).

An existing entry keeps its own rows. It reads them as it does today, so no installation migrates anything on upgrade, and a repository with one branch never has a store.

### Writing a chunk

One function replaces the direct insert into `code_chunks` for a shared branch:

1. It writes the member row first, then the store row, always: a new chunk, and also a chunk the store already holds, with the same key and content and a newer version. The vector comes from embedding reuse, as for any rewritten chunk.
2. A chunk that moves in the file moves its member row. A chunk that is gone tombstones its member row.
3. It does not check whether the chunk is in the store, and keeps no list of what it intends to write.

### Reading

One function turns a branch's chunk statement into a read of the store, limited to the branch's member rows. For a branch with rows of its own the statement is today's, unchanged. A chunk read that is not classified one way or the other fails a unit test.

### Freeing

A branch's removal, and a pass once a day, free the store rows no member names. Under one lease per store (`pass_lease` in `server/code/app/index/entry_lock.py`, the lease kind the ingest pass takes), the pass takes a bound, reads the member rows, and deletes the store rows older than the bound that no member names. It is safe because a writer always writes a fresh version of the chunks it names, and the one step that names rows without writing them, the build's copy from a sibling, holds the same lease.

### Pin

`code.repo.pin` materializes a branch's chunks in its own namespace, in place on the same entry: it copies the branch's view of the store into rows of its own, clears `content_store`, and the member rows go at the next freeing. A reader that has not seen the change yet still reads the store correctly. The move goes one way. A grant to someone outside the org's read rule, or a restriction, on a shared branch is refused with the answer "pin it first", so an outsider never reads shared rows. The grant is accepted once the pin has finished and the branch reads its own rows.

### Mixed versions and rollback

A shared branch exists only when every live server can read it, and builds N-1 and N serve side by side by the [rolling-upgrade rules](rolling-upgrades.md). To return to a build that cannot read the store, pin every shared branch first: the branches then read rows of their own, which every build reads. Both authorities, the KeeperMap-backed one included, use the same registry column and the same lease, and so does [Loom Lite](loom-lite.md).

### Limits

1. A branch with rows of its own cannot be turned shared in place: remove it and add it again. Branches added before the store keep their rows and do not share with each other.
2. With `--context-callees` the caller names in a shared chunk's text are those of the last writer.
3. The bound the freeing pass takes is a time. Whether a deployment on a Keeper needs a bound that does not depend on a clock is open.
4. Read speed of a shared branch is what the store read costs. Tuning the index is a separate change.

### Example

A repository `team/app` has `develop` as its remote default and one indexed entry, `code-app`, on `develop`. A team note is saved in `code-app` as a lesson.

1. **Upgrade.** The entry keeps its rows, its note and its links. `content_store` is empty, so nothing is read from a store and no store exists.
2. **A release branch.** `code.repo.add_branch` adds `release-2.4`. It shares: the store `crs-…` is created, the build copies the content rows `release-2.4` needs from `develop` into it, and writes the member rows. Its namespace, `code-app-release-2.4`, holds its graph, grants and memories. The trunk is still `develop`, which sorts first of the two names.
3. **A second shared branch.** `feature-x` is added the same way. Its member rows name some of the chunks `release-2.4` also names, and the store holds each of them once.
4. **Pin.** `code.repo.pin` on `release-2.4` copies its chunks into rows of `code-app-release-2.4`, switches its reads there and clears `content_store`. The namespace, graph, grants and memories are the ones it had. A grant to someone outside the org's read rule, refused before, is now accepted.
5. **Removal while another member serves.** `code.repo.remove` erases `code-app-release-2.4`: its rows, its memories and its member rows. The freeing pass then deletes store rows that no member names and keeps every row `feature-x` names. The note in `code-app` is untouched.

## Part B: the next contracts

Part B is a proposal. It changes no behaviour in main and adds no code.

### A primary branch is a role, recorded

Links and repository-level memories resolve against the trunk, and the trunk follows names (point 2 above). A branch that is added or renamed can take the role without anyone choosing it.

The proposal is a repository's primary reference branch, recorded as a role:

1. Its initial value is the remote's default branch (`code.repo.remote_branches` answers `default_branch`). A name such as `main` or `master` has no special meaning.
2. It changes by an explicit operation, so a branch added, renamed or removed never moves it.
3. Links resolve against its indexed head, through the store when the repository has one. A link read on another branch is still checked against the branch it names, as today.
4. When the primary entry is retired, links stay unresolved until a primary is chosen, and are then made again by an explicit relink. Today the relink starts only when a namespace not seen before appears, so a removed trunk leaves its links hidden and not repaired (`server/memory/workers/code_links.py`).
5. The primary is not the base a new branch is built from. That is the nearest eligible sibling, and it differs for every new branch.

### Where repository-level memories live

A memory that belongs to a repository and not to one branch lives today in a branch's code namespace, and the removal of that branch erases it (point 4 above). Two contracts keep it:

| Option                                                                                 | What it changes                                                                                                                                                                                                                         |
| -------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Guard the removal of the primary entry while it holds memories or other branches exist | The memories stay where they are. `code.repo.remove` refuses, or names the memories it would erase, until the primary is changed.                                                                                                       |
| An ordinary memory namespace for the repository, outliving every branch                | The memories have the ordinary gates and no dependence on a branch. Links are made for memories tagged `repo:<id>`, which `code_namespace_for` already accepts, against the primary. Existing memories stay where they are until moved. |

A `crs-` namespace is not a candidate. The gate refuses every request that names one, `refuse_unwritable_name` (`server/identity/app/namespace.py`) refuses to write one, the link worker selects memories only from code namespaces and `repo:` tags, and org-wide reads leave the form out.

### Moving authored memories

If memories are ever moved from a branch's namespace to a repository home, the move is a procedure with checks, not one write that switches a pointer. A copy at revision 7 in the new home, a delete of the memory in the source before the switch, and an idempotent retry of the switch publish revision 7 again: the deleted memory comes back. The move therefore:

1. Catches up writes and tombstones made in the source after the copy, until the two homes agree.
2. Checks, before the switch, that every reader of a moved memory may read it in the new home and that its links are made.
3. Keeps the old home readable until every older reader is retired.

A compare-and-set on the row that records the choice publishes it atomically. It is not a transaction across the memory, link and registry stores, so the checks above cannot be replaced by it.

### Example

A repository `team/app` records `develop` as its primary. A repository-level memory, "migrations are reviewed by the platform team", lives in the repository's memory namespace under the second option. A branch-specific memory lives in `code-app-release-2.4`. The maintainer changes the primary to `release-2.4`, after it is indexed, and removes `develop`.

1. The primary is `release-2.4`, by the explicit change. The removal of `develop` does not choose a successor.
2. The repository-level memory stays readable: its namespace does not belong to a branch. Its links are made again against `release-2.4` by the explicit relink.
3. The branch-specific memory keeps its namespace and its lifecycle: it is erased with `code-app-release-2.4` and not before.

## Open questions

1. Does background adoption of already indexed branches into the store belong in the change that adds shared storage, or in the next one? Adoption fills the store and the member rows while the entry keeps serving, and each branch then switches its read route by itself.
2. For repository-level memories: a guard on removing the primary entry, or an ordinary memory namespace that outlives every branch?

## Source entry points

| Path                                                                            | Holds                                                                |
| ------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| `server/code/domain/index/repos.py`                                             | `TRUNK_BRANCHES`, `_trunk_rank`, `repo_members`.                     |
| `server/code/app/memory_links.py`, `server/code/app/repo_scope.py`              | `trunk_namespace`, `trunk_namespace_of`.                             |
| `server/memory/app/code_link_reads.py`, `server/memory/app/code_links.py`       | `code_namespace_for`, `inputs_hash`; link making and `_sort_out`.    |
| `server/memory/workers/code_links.py`, `server/memory/app/code_link_cursors.py` | When a relink starts.                                                |
| `server/code/app/repo_admin.py`, `server/code/app/index/retire.py`              | `code.repo.add_branch`, `code.repo.remove`, the erasure of an entry. |
| `server/core/naming.py`, `server/auth/authz.py`                                 | The reserved `crs-` form and the gate that refuses it.               |
| `server/code/app/index/entry_lock.py`                                           | `pass_lease`, the lease the freeing pass and the copy take.          |

## Invariants

1. A namespace is one repository branch. Its memories, grants and graph never move with its storage.
2. No answer mixes commits.
3. A chunk row a member names is never deleted.
4. A branch with a grant outside the org's read rule never reads shared rows.
5. No memory is written to a `crs-` namespace.
6. A move of memories is never one write.
