# Repositories with several branches

Loom indexes each branch in its own namespace. A repository's trunk is selected by branch name, and memory links use that branch as their code reference. Part A describes how branches share chunk storage while keeping their namespaces. Part B proposes a recorded primary branch and a home for repository-level memories. See [repositories](../features/code-index/repositories.md) for branch operations and [code index architecture](code-index-architecture.md) for how files become chunks.

## Branches, the trunk and memories

1. **A namespace per branch.** `code.repo.add_branch` registers one code entry for each branch. Every code table is keyed by `(org, namespace)`, so a branch that shares nothing stores a file again that is the same on another branch. A repository is the set of entries of one org whose `repo` string is equal (`repo_members` in `server/code/domain/index/repos.py`).
2. **The trunk is computed from names.** `repo_members` sorts a repository's entries by `_trunk_rank`: `master` and `main` (`TRUNK_BRANCHES`) tie at rank 0, a name that starts with a digit is rank 1, newest numbers first, and every other name is rank 2, by name. The first entry is the trunk. Nothing is stored: `trunk_namespace` (`server/code/app/memory_links.py`) derives it on each read. A repository whose default branch is `develop` and that has a branch `2.4` has `2.4` for its trunk.
3. **Memories have two homes.** A memory about a repository is an ordinary memory row tagged `repo:<id>`, or a row whose namespace is a code namespace of the repository (a lesson saved there). `code_namespace_for` (`server/memory/app/code_link_reads.py`) maps either to the trunk's namespace, and a memory's links are made against it. A link is served only while its `inputs_hash`, which includes the trunk's namespace, equals the hash of the memory as it is.
4. **Removing an entry erases its namespace.** `code.repo.remove` erases the entry's `code_*` rows and the memories whose namespace it is (`server/code/app/index/retire.py`). Links of memories that live elsewhere stay as rows and are hidden when the trunk has changed.
5. **A store name is reserved.** `crs-` and exactly 24 lowercase hexadecimal digits (`is_store_name` in `server/core/naming.py`) is refused by the authorization gate for every request, with auth off too, and left out of org-wide reads and exports. The one exception is an erasure: a platform admin may name a store in the scope of `erasure.request` (`server/erasure/app/handlers.py`; [rolling upgrades](rolling-upgrades.md), rule 68).

## Part A: branches share chunk storage

Sharing reuses eligible chunks across branches and leaves the branch graph in its own namespace. A branch with rows of its own is read by the same SQL as a repository without a store. A branch serves one indexed revision, and erasing it preserves the chunks another branch still names.

### Shape

| Piece                                | Holds                                                                                                                            |
| ------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------- |
| The branch's namespace               | Its manifest, graph, grants and memories. The same namespace serves the branch when shared or pinned.                            |
| `content_store` on `loom.code_repos` | The branch's chunk read route. An empty value selects its own namespace. A store name selects the repository's store.            |
| `pinned` on `loom.code_repos`        | Whether the branch has rows of its own by choice: added with `pinned`, or given them by `code.repo.pin`.                         |
| The store (`crs-<24 hex>`)           | Shared chunk payloads. The reserved-name contract limits access to Loom's internal store paths.                                  |
| `loom.code_chunk_members`            | Per branch and chunk, for every model: its own `start_line`, `end_line`, `kind`, `doc_lines`, `symbol_ids` and `indexed_commit`. |

A shared row represents a payload both branches can use. The member row carries branch-specific positions, symbol IDs and the indexed commit. Content, lexemes, description and vector may be shared when they are equivalent for both branches. An identical file can still acquire branch-specific retrieval metadata, as in the caller-context limit below. Branches keep their existing registry entries on both storage authorities.

### Adding a branch

A new index shares by default where its access rules allow it, whether it is a repository's first (`code.repo.add`), one of the extra `branches` of that call or a branch added with `code.repo.add_branch`; `pinned` on either operation gives it rows of its own. The choice is made once, in the registration, after the final classification and under the account claim. It is built in full by the ingest, as any branch is, and writes its member rows and its chunks' store rows. A chunk's id is made from the store's name, not the branch's, and from what the text it is embedded from holds: the file's path in the branch's tree (`.claude/settings.json` on `main` and on `fix/x` is the same path), the scope, the body, the signature of the function it is cut from and its structural description (a SQL statement's `-- Tags:` header). Two shared branches write a chunk they both embed from the same text under one key, and the store holds it once (`content_stores.chunk_id_in`). The ingest reads the signature and the description from the file; the copy of an existing index reads them from the head of the text each row was embedded with, so a row embedded with an older signature gets an id of its own. A file that moves or is renamed gives new chunks. A restricted branch keeps rows of its own. A shared branch is added only once every live server can read it (`machines.require_fleet`).

The chunk size and the chunker are the deployment's, the same for every branch. The embedding exclusions (`embed_exclude`) are a branch's own, and they decide what its own ingest sends to the embedding provider: a chunk of a path they name is written without a vector, with the `unembedded by design` marker, as on main. The store holds one row of a chunk, ranked by its version (below): a row with a vector ranks above any stub, and a stub written without the marker ranks above one written with it. So a chunk another branch embeds keeps its vector, and every branch that names the chunk reads it, as a branch with rows of its own keeps the vectors of a path written before a glob was added; and a chunk some branch wants embedded is embedded, whatever the order of the writes. Every read takes the store row as ranked, as main reads a row of its own: the embedded and embeddable counts, the stubs a backfill lists, the stubs the embedding recovery sends, a re-embed, and a pin's copy. Exclusions are not read again at read time. A reference fixture is unembedded for every branch.

A member row names a chunk whatever model its rows are embedded with: a chunk's id is made from its text, not from the model. The store's rows of a chunk under every model (the served one, a second model's, a prefix twin's) serve each branch that names it, and a statement reads the model it names.

How the store gets its first content depends on what the repository holds:

| Repository                   | First index                                                                              | What the store holds                     |
| ---------------------------- | ---------------------------------------------------------------------------------------- | ---------------------------------------- |
| New                          | `code.repo.add` creates the store and the index writes into it. Nothing is stored twice. | That index, then each shared branch      |
| Indexed with rows of its own | It keeps them and is read from them. The first shared branch creates the store.          | The existing index and the shared branch |

An upgrade changes neither the rows nor the reads of an existing index, an operator entry from the configuration among them, and a repository to which no shared branch is added gets no store. Filling the store, switching to it and pinning all preserve the repository's trunk selection and memory ownership.

An entry of the deployment configuration follows the same rule, read from the data and decided once per process when the registry has been read, so that a stored access row that restricts it counts: an entry whose namespace holds chunk rows of its own is an existing index and keeps them (the repository's store takes a copy once it has a shared branch), whichever model they are of: every `code_` table that holds or held chunk rows is asked, also one whose mapping was removed, so the answer is the same once the mapping is back; an entry whose namespace holds member rows is one of a store's branches and goes on reading the store its chunks are in, also when the configuration names its repository otherwise than before (another spelling, another name); an entry with neither is new and shares from its first `loom code backfill`, which writes the member rows and the store rows, once every live server reads the shared form, or no server is live (until then it is not decided, and its writes wait). Each entry is decided by its own data, whatever the order of the entries and whatever their exclusions. A restricted entry, or one another instance indexes, keeps rows of its own; one that holds member rows and no rows of its own shared before its configuration changed, and is refused: it is logged and stays undecided, its writes wait, and its member rows keep the store's rows they name until it is listed as it was or removed. So is one whose member rows name chunks of two stores, since its rows do not say which is its own. Entries with the same `repo` form one repository whatever remote each fetches (`remote.repository_key`), so a fork from another remote shares the store, and a shared branch takes the vectors its store already holds. The same grouping decides the rest: such a branch takes its trunk's readers as any branch does (a restricted one keeps rows of its own and its own readers), and is a sibling in `code.branch.diff`. Its `repo:<id>` stays that of its own remote, so what is saved from a checkout of the fork stays with the fork. The repository's documents belong to the entry on the remote of the operator's entries (of the one marked `trunk`, when one is), else of the entry registered first, never to a fork added later. Its mirror, its duplicate check and its provider calls stay per remote, so the ahead and behind of a diff between branches of two mirrors stays `no_shared_mirror`. Every decision of this page that reads the registry's rows counts such an entry too: whether the repository has a shared branch (the copy of an index with rows of its own), which indexes let go of the store, and the grant that needs `PIN_FIRST`, which a restriction of an entry is refused while its data says it shares. A maintainer's access row decides nothing of an entry's route: the freeing lets go of an entry only when its route is decided as rows of its own. The route of an entry does not change while the process runs; an entry whose read failed is decided by the next registry read or by its next writer, and only its own writes wait meanwhile. With `code_self_service_enabled` false there is no registry to read: the routes are decided where it would be read and where a writer takes its claim, by the same rule, except that a new entry keeps rows of its own; an entry that shared goes on reading the store, also while a server of an older build is live, and an entry whose read failed stays undecided and its writes wait, as with self-service on. `code.repo.pin` refuses an operator entry (`NOT_A_REPO`), an access row of it included: its route is read from its data, not from a row a pin could write.

### Existing indexes

Once a repository has a store, an index with rows of its own is held there too, unless it is `pinned` or restricted. All branches of the repository are then peers in one store, and an existing index can later switch to it without being removed and indexed again, which would erase the memories of its namespace.

The ingest pass of the existing index copies it there, and copies what changed since in every later pass. The marker is the newest chunk row version copied, kept in `loom.code_index_state`; without one, every file is to be copied.

1. **Claim** the index (a lease, `server/core/leases.py`) and, under the claim, read its marker and its registry row (`grants.granted`). The marker the copy starts from is the one read under the claim. An index that is pinned, restricted, shared or being erased, or whose namespace was given to another repository or branch meanwhile, is not copied: nothing of it is changed, and the pass logs why. If the claim is held by someone else, the next pass copies.
2. **Take the next batch** of files with a chunk row newer than the marker, oldest change first. If there are none, release the claim and stop.
3. **Renew the claim and copy the batch.** Finished: move the marker and go to 2. Not finished after 90 seconds: set the batch size to 80% of the files that got done and go to 2; the marker stays, and a file copied again gives the same rows. A chunk's id in the store is made from the same fields as its own and the ordinal of the chunk among its file's repeats, which is found by trying ordinals up to a bound until the row's own id is made; a chunk for which none matches is left out and logged, and does not hold the marker. If not even the first few files got done, release the claim and stop; the next pass goes on from the marker.

An ingest pass has a time budget. Once it is spent, the copy stops after the batch it is in, and the next pass goes on from the marker. Every pass copies at least one batch.

A batch writes as any other write does: the member rows, one for each chunk whatever the models its rows are embedded with, with a tombstone for each chunk a file lost, then the store rows of every model, copied with their vectors under the id made from the store's name. No text is embedded.

`code.repo.add_branch` does not wait for the copy. The new branch is indexed on its own, a chunk both hold has one id, and the store ends with the same chunks whichever finishes first.

The pass copies the index under the index's refresh lease ([How an operation holds a claim](#how-an-operation-holds-a-claim)), so `code.repo.remove`, `code.repo.remove_all`, `code.repo.set_access` and `code.repo.pin` on it wait for the pass to give the lease up and are refused with `BUSY` before they change anything when it stays held; an erasure waits for the copy as it does for a running pass. They hold the lease while they work, so a copy does not start under them. Reads, new commits and added branches are not held up: a commit writes newer rows, and the next pass copies those.

A claim lapses `entry_lease_ttl_s()` after its last renewal (three times the write timeout, at least 180 seconds), and only step 3 renews it. A copy that hangs or dies therefore holds nothing for longer than that, and the next pass goes on from the marker.

The existing index is read from its own rows by the same statements as before; no read uses its member rows. The cost is a second copy of its chunks until it switches. Switching sets `content_store` under the same claim once the marker has reached the index's newest row, and then deletes its own rows; it is a separate step.

### Writing a chunk

One function writes the chunks of a branch (`content_store.write_chunk_rows`). For a branch with rows of its own it inserts into `code_chunks`. For a shared branch:

1. A chunk new to the branch writes its member row first and then its store row, also when the store already holds it: the same key and content under a newer version. The vector comes from embedding reuse, as for any rewritten chunk.
2. A chunk that moves in the file writes its member row alone. A chunk that is gone tombstones its member row.
3. It keeps no list of what it intends to write and reads nothing of the store. A store row is written under a version that ranks it (`content_store.ranked_version`): a row with a vector, or a tombstone, has the top bit set, and a stub without the `unembedded by design` marker the bit below it. So a stub never replaces a vector, and a marked stub never replaces one a branch wants embedded, whatever the order of the inserts or of the buffering that holds them back. The embedding recovery pages its scan by the clock part of a version, below both bits, and a copy writes each row under a clock of its own, as every other writer does, so a page never ends inside one clock.

A write that stops between the two leaves a member row without its store row. A read does not return such a chunk; the file's next reconcile writes both rows again, or retires the member row when the file no longer has the chunk.

### Reading

One function turns a branch's chunk statement into a read of the store, limited to the branch's member rows. For a branch with rows of its own the statement runs as it was given. A chunk read that is not classified one way or the other fails a unit test. The join costs a shared branch time that a branch with rows of its own does not spend.

### Freeing

Branch removal and periodic cleanup free a store row, of every model, once no live member row names its chunk, and with it the chunk's row of the lexical statistics (`code_doc_stats`) and each term no named chunk holds (`code_term_freq`), under a per-store lease (`pass_lease` in `server/code/app/index/entry_lock.py`) that a pin takes too. The freeing reads no writer's clock: a DELETE changes only the parts that exist when it is submitted and reads the member rows as it runs, and a writer puts its member row in before its store row and always writes the store row of a chunk it names. So a row the freeing can take was inserted after its member row, and a row inserted later is not its to take. A member row counts whatever branch it is of. The member rows of a `pinned` branch stop counting once every serving process reads it from its own rows. Those of a restricted index that is not pinned stop counting at once: it never shared, so no process reads the store through them, and `code.repo.set_access` frees them when it restricts the index. A freeing resets the copy marker of such an index before it deletes any row, so one that stops half way leaves the index to be copied again; then it deletes the member rows that no longer count, then the lexical rows and last the chunk rows, and a store that holds either of the last two, or whose repository has a branch that let go and still has member rows, is listed for the next freeing, so one cut short is finished by it. Those of any other existing index keep what it holds in the store.

### Pin

`code.repo.pin` materializes the branch's chunks in its own namespace, clears `content_store` once the local rows are ready and sets `pinned`, so the branch is not filled into the store again. What an earlier try that was cut short left in the branch's own namespace goes first: its rows in every chunk table Loom names (the `code_` tables with a chunk id and a model, and every table the vector mapping names), and the lexical rows their insert made, each delete on the pin's path of the governance journal. The copy writes the same tables, so a model whose mapping was removed before the pin has its rows when the mapping is restored. An index that has rows of its own and is not `pinned` gets the marker alone, with nothing copied, and is then no longer held in the store. The member rows of a pinned branch stay until every serving process reads the branch from its own rows, so a replica with an older view of the registry still reads it whole. The tombstones an interrupted repair left in its member rows (written after the branch's head and not settled by the receipt of a finished repair, or of a file with no live chunk left) become tombstones of its own rows that carry no model, so the branch reads as unfinished whatever model is served. The pin reads what it copies with sequential consistency. A shared branch refuses an outside grant and a restriction with `PIN_FIRST`, because both need rows of its own.

### A model switch

Upstream's two ways to change the embedding model work on a store as on any namespace, and nothing is refused while a branch shares one.

1. **A second model beside the served one** (`loom code reembed`, then the served model set to it). The run of each branch writes the chunks it holds under the second model, the store rows alone for a shared branch (its member rows, their lines and versions, stay as they are); a chunk another branch's run has written already is skipped, as a chunk the run wrote before it stopped is, so each chunk of the store is embedded once; a second-model row without a vector is skipped only while the store's row of the chunk is unembedded by design too, so a chunk a sibling has embedded since is embedded under the second model as well. An index with rows of its own is re-embedded in its own rows, and the copy carries those rows into the store. A branch added during the run is indexed under the served model, as any branch is; the run reaches its chunks when it is run for that branch, and the ones it shares with another branch are already there. New commits are indexed under the served model throughout. The two models' rows stay side by side, and reads name the served one; the switch is the setting.
2. **The rebuild from the dashboard** re-embeds every row of the chunk tables into the new model, the store's included, once each, and publishes them in place of the old ones. Member rows carry no model, so they name the new rows as they named the old ones. While it runs, the server holds work as main does for any namespace (`model_work_gate`: a request is answered that a model change is in progress, a worker waits); the store adds no condition of its own.

### How an operation holds a claim

Whatever writes a shared branch's member or chunk rows, or its registry row, holds the entry's refresh lease (`code_refresh:<org>/<namespace>`), the lease `code.refresh` and the ingest pass hold while they index an entry, taken through `grants`:

1. One writer. The ingest pass holds it for each entry under Postgres, and takes it under ClickHouse too for the entries that share the store or are copied into it, without waiting, skipping an entry whose lease is held; `code.refresh` holds it, and on a shared branch waits for it under ClickHouse as it does under Postgres. `loom code backfill` in every phase, `loom code reconcile --heal`, the re-embed and the other command-line writers of a branch's rows wait for it as long as a pass may hold it; pin, the removal and the access change wait no longer than their request leaves before the share of its write deadline its writes keep (`write_deadline.HANDOFF_BEFORE_DEADLINE_S`), one budget for all the branches of `code.repo.remove_all`. Each is refused with `BUSY` when it stays held, with nothing changed, naming the holder its last attempt read; `code.index_status` names who holds the lease and since when (`refresh_held_by`, `refresh_held_since`). The copy into the store runs inside the pass, only while the pass holds the index's lease: a pass that chose the index before its repository's first shared branch was added holds none for it and leaves the copy to the next pass, which takes the lease first; its own lease (`code_store_copy`) keeps the copy's batches and marker, which an erasure waits for and the freeing takes, without waiting, for each branch whose marker and member rows it writes. The store's lease stays for decisions over the whole store (the freeing, embed recovery). A command and the pass act on the entry they selected: one removed meanwhile is refused `NOT_A_REPO`, one added again with another repository, remote or branch `BUSY`, as is an entry whose route is not decided. The registry is read under the lease with sequential consistency. A branch with rows of its own that is not copied takes none in a ClickHouse pass.
2. A grant is renewed, and its loss stops the work: the block is cancelled and every write of the code store checks every lease the operation holds, not only the innermost, so nothing is written or published after the loss.
3. The route is part of the grant. What the lease read under it (the store a branch reads from and writes to, `""` for rows of its own) is the route of the writes inside it, never the process's registry snapshot. A write of a shared branch outside a grant, and a write of an operator entry whose route could not be decided, is refused. The decisions that used to be read before the claim (the source's classification when a branch is added, `PIN_FIRST` in the access change, whether the repository still shares in the copy) are read under it.
4. A refusal comes before any change: the removal checks the legal hold and the write deadline before the card moves, and a registration clears the stale tracker links of its name and writes its creator's grant before its entry, as on main, so a failure of either leaves no entry to retry against. Two writers of one store row stay a rule in the data, the rank bits.
5. Each of these has one test for the way it can fail, over every operation that writes: the lease lost in the middle, a pin between the snapshot and the write, a refusal after which nothing changed, and a second writer.

### Mixed versions and rollback

Branches with rows of their own keep serving while builds N-1 and N overlap under the [rolling-upgrade rules](rolling-upgrades.md). A build that cannot read the store finds no chunks under a shared branch, so every shared branch is pinned or removed before such a build serves. An existing index needs nothing: it is served from its own rows throughout, and rows written by a build that does not copy are newer than the marker, so the next pass of a build that does copies them. A configuration entry with no rows yet is decided as shared only once every live server reads the shared form, as an add from the page waits for it; until then its writes wait.

### Limits

1. An existing index is stored twice from the first shared branch until it switches to the store. Removing it and adding it again also ends the second copy, but erases the memories its namespace owns.
2. When the last shared branch of a repository is removed, what the store holds of an existing index stays as it was. The copy goes on from the marker once a shared branch is added again.
3. With `--context-callees`, or with an LLM description, the text a chunk is embedded from can differ across branches beyond its signature and structural description. A shared row keeps the last writer's text.
4. The freeing relies on ClickHouse applying a DELETE to the parts that exist when it is submitted, and on a writer's two inserts being complete before it goes on.
5. An operator entry's route is decided once per process, from the data; a first backfill by another process, or a configuration change, is seen after a restart.
6. The lexical leg of a shared branch's search reads the store's word statistics (`code_term_df`, `code_term_freq`, `code_doc_stats`), over every branch's chunks and the copies of existing indexes, so its ranking can differ from the same branch pinned, and moves when another branch is added. The vector and grep legs read the branch's own lines either way. A term the freeing leaves, since a named chunk holds it, keeps the freed chunks in its document count (`code_term_freq`), as it keeps a chunk a branch with rows of its own retired.
7. The pin, the purge and the freeing reach the tables Loom names: the `code_` tables and the tables the vector mapping names. A table outside the prefix that the mapping no longer names keeps the rows written to it and is not asked when an entry's route is decided, as main's purge leaves any table outside the prefix, and the pin and the freeing leave a `code_` table that is no ReplacingMergeTree, which no chunk table is; finding tables by their columns would reach an operator's own copies.

### Example

A repository `team/app` has `develop` as its remote default and one indexed entry, `code-app-develop`, on `develop`. A team note is saved in `code-app-develop` as a lesson.

1. **Upgrade.** The entry keeps its rows, its note and its links. `content_store` is empty, so nothing is read from a store and no store exists.
2. **A release branch.** `code.repo.add_branch` adds `release-2.4`. It shares: the store `crs-…` is created, the build indexes the branch in full and writes its member rows and store rows. Its namespace, `code-app-release-2-4`, holds its graph, grants and memories. The next pass of `code-app-develop` puts its chunks into the store too, and each later commit to `develop` updates them there. `develop` is still read from its own rows, and is still the trunk: it sorts first of the two names.
3. **A second shared branch.** `feature-x` is added the same way. Its member rows name some of the chunks `develop` and `release-2.4` also name, and the store holds each of them once.
4. **Pin.** `code.repo.pin` on `release-2.4` copies its chunks into rows of `code-app-release-2-4`, switches its reads there and clears `content_store`. The namespace, graph, grants and memories are the ones it had. An outside grant is accepted from then on.
5. **Removal while another member serves.** `code.repo.remove` erases `code-app-release-2-4`: its rows, its memories and its member rows. The freeing pass then deletes store rows that no member names and keeps every row `develop` or `feature-x` names. The note in `code-app-develop` is untouched.

## Part B: the next contracts

Part B is a proposal. It changes no behaviour in main and adds no code.

### A primary branch is a role, recorded

Links and repository-level memories resolve against the trunk, and the trunk follows names (point 2 above). A branch that is added or renamed can take the role without anyone choosing it.

The proposal is a repository's primary reference branch, recorded as a role:

1. Its initial value is the remote's default branch (`code.repo.remote_branches` answers `default_branch`). A name such as `main` or `master` has no special meaning.
2. An explicit operation changes the primary. Adding, renaming or retiring an entry does not appoint a different branch.
3. Links are checked against the primary's published revision and its branch-local files and symbols. A branch-scoped read checks the branch it names.
4. Retiring the primary leaves the reference unresolved until a replacement is chosen and relinked. The current backfill wakes when a namespace appears. Retiring a namespace can hide old links without triggering that backfill (`server/memory/workers/code_links.py`).
5. The primary has no part in building another branch. A new branch is indexed in full and reuses the vectors of the entry it is added from.

### Where repository-level memories live

A team memory written into a branch namespace shares that namespace's lifetime. Memories with a repository tag can also live in an ordinary memory namespace. The proposal asks where to keep team memories that should outlive a branch.

| Option                                                                  | What it changes                                                                                                                                                                                                                         |
| ----------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Guard removal where a branch owns team memories                         | The operation makes the erasure explicit or refuses retirement while the memories are needed. Reassigning the primary changes the link target. Memory ownership stays with the original namespace.                                      |
| An ordinary memory namespace for the repository, outliving every branch | The memories have the ordinary gates and no dependence on a branch. Links are made for memories tagged `repo:<id>`, which `code_namespace_for` already accepts, against the primary. Existing memories stay where they are until moved. |

A `crs-` namespace is not a candidate. The gate refuses every request that reads or writes one (a platform admin's `erasure.request` may name one, to erase it), `refuse_unwritable_name` (`server/identity/app/namespace.py`) refuses to write one, the link worker selects memories only from code namespaces and `repo:` tags, and org-wide reads leave the form out.

### Moving authored memories

If memories are ever moved from a branch's namespace to a repository home, the move is a procedure with checks, not one write that switches a pointer. A copy at revision 7 in the new home, a delete of the memory in the source before the switch, and an idempotent retry of the switch publish revision 7 again: the deleted memory comes back. The move therefore:

1. Copies the memories and catches up writes and tombstones through a cutover boundary.
2. Checks before switching that the destination preserves the intended readers and that its links are ready.
3. Switches serving readers to the verified destination and retires the source after it is safe to do so.

A compare-and-set can publish the selected route once those conditions hold. The memory, link and registry stores keep their own write boundaries.

### Example

A repository `team/app` records `develop` as its primary. A repository-level memory, "migrations are reviewed by the platform team", lives in the repository's memory namespace under the second option. A branch-specific memory lives in `code-app-release-2-4`. The maintainer changes the primary to `release-2.4`, after it is indexed, and removes `develop`.

1. The primary is `release-2.4`, by the explicit change. The removal of `develop` does not choose a successor.
2. The repository-level memory stays readable: its namespace does not belong to a branch. Its links are made again against `release-2.4` by the explicit relink.
3. The branch-specific memory keeps its namespace and its lifecycle: it is erased with `code-app-release-2-4` and not before.

## Open questions

1. Should repository-level memories have an ordinary namespace that outlives every branch? What retirement behavior should protect team memories that already live in branch namespaces?

## Source entry points

| Path                                                                            | Holds                                                                |
| ------------------------------------------------------------------------------- | -------------------------------------------------------------------- |
| `server/code/domain/index/repos.py`                                             | `TRUNK_BRANCHES`, `_trunk_rank`, `repo_members`.                     |
| `server/code/app/memory_links.py`, `server/code/app/repo_scope.py`              | `trunk_namespace`, `trunk_namespace_of`.                             |
| `server/memory/app/code_link_reads.py`, `server/memory/app/code_links.py`       | `code_namespace_for`, `inputs_hash`; link making and `_sort_out`.    |
| `server/memory/workers/code_links.py`, `server/memory/app/code_link_cursors.py` | When a relink starts.                                                |
| `server/code/app/repo_admin.py`, `server/code/app/index/retire.py`              | `code.repo.add_branch`, `code.repo.remove`, the erasure of an entry. |
| `server/core/naming.py`, `server/auth/authz.py`                                 | The reserved `crs-` form and the gate that refuses it.               |
| `server/code/app/index/entry_lock.py`                                           | `pass_lease`, the lease the freeing pass and a pin take.             |
| `server/code/app/index/store_fill.py`                                           | The copy of an existing index into the store, its claim and marker.  |

## Invariants

1. Each indexed branch keeps its namespace, memories, grants and graph when its storage changes.
2. An index with rows of its own is read from them alone, whatever the store holds.
3. No answer mixes commits.
4. A chunk row a member names is never deleted.
5. A branch with a grant outside the org's read rule never reads shared rows.
6. No chunk of a restricted index is copied into a store.
7. No memory is written to a `crs-` namespace.
8. A move of memories is never one write.
