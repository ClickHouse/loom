# Living documents

A memory that names code holds links to that code, called anchors, and the
`memory_code_links` worker follows each anchor as the code changes on trunk
([memories linked to code](../concepts/memory.md#memories-linked-to-code)). This page
explains how the code plane follows anchors. Memories' code links are the only anchors,
and the engine reads them through a subject, so another table of anchors can be
followed by the same rules.

## Following code

One engine, `server/code/app/anchor_follow.py`, decides how anchored code moved, changed
or went between the commit an anchor was last checked at and a repository's indexed head:
a rename in its file, a move to another file, an edit, a removal. The states it gives an
anchor, and when, are those
[memories linked to code](../concepts/memory.md#memories-linked-to-code) lists. The engine
reads no anchor table and no setting: it reads and writes anchors through a subject, and
it reads the repository through the `RepoReads` the subject's pass makes.

### The subject

A subject is an `AnchorSubject`: one table of anchors, whose rows carry the follow
columns of `FollowRow` (`server/code/domain/anchor_rows.py`) with these names and types.
The engine asks it for:

- the rows to recheck: every row of a code namespace, the rows on some paths, the rows
  last checked at some commits, the rows lost for some days, and a page of the rows no
  pass has covered;
- what each file anchor reads at the head (`FileRead`): the fingerprint of the lines
  that hold a name its subject cites, and the definitions that replace it;
- the moves still current: a move of a row its writer replaced since the engine read it
  is dropped;
- the writes: one new version per moved row, and the rows found unchanged written
  covered.

A subject keeps its own version arithmetic and decides what a move writes beyond the
follow columns. `anchor_follow.former_of`, `baseline_moved`, `checked_at` and `anchored`
compute the follow columns of a moved row the same way for every subject.

Memories' code links are the subject `code_link_recheck.MEMORY_LINKS` over
`loom.memory_code_links`. `LinkRow` adds the memory's columns to `FollowRow`.

### Passes and cursors

A pass calls the engine once per repository, under that repository's lease:

- `follow_to` follows the anchors from the checked head to the indexed head and records
  the new checked head. A pass a deadline cut at another head is finished there first,
  so every head is followed in turn; one whose head a history rewrite took restarts in
  full, as after a force-push.
- `retry_unparsed` rechecks the anchors on paths whose file did not parse, each from
  the commit it was last checked at.
- `catch_up` covers the anchors an older build inserted, `batch` of them a call, in key
  order.

Each subject names the `loom.code_index_state` namespace of its cursors and the state key
of its checked head, so two subjects never share a cursor:

- `recheck/{org}/{code namespace}`: the head being followed and the last path done,
  written every 50 paths, so a cut pass resumes;
- `unparsed/{org}/{code namespace}`: the paths owed a recheck;
- `seen/{org}/{code namespace}`: where the catch-up resumes;
- the checked head, in the code namespace's own state row under the subject's mark.

Memories' links keep their cursors under the namespace `memory_code_links` and their
checked head under `memory_links_checked`.

### Repository reads

`RepoReads` (`server/code/app/anchor_reads.py`) makes each git read of a pass once:
files parsed at a commit, ranges, ancestry, the files a range touched, and the
successors a search found. A pass makes its own, so no cache crosses passes or
subjects. The cache of the commit at which a name left its file is shared: it holds
facts of the repository's history alone.

Its mirror searches are bounded by the subject's `MirrorLimits`: how many files a range
may change for the mirror to be searched, and how many files may name a lost name for
the mirror's answer to be used. Memories' links read
`LOOM_MEMORY_CODE_LINKS_MIRROR_CHANGED_FILES` and
`LOOM_MEMORY_CODE_LINKS_MIRROR_NAMING_FILES` when their pass starts. The log lines of
`RepoReads` start with its subject's label (`memory links`).

## Invariants

- The engine imports only the code plane and `server.core`; the memory plane imports the
  code plane's engine
  (`tests/unit/test_package_contracts.py::test_the_follow_engine_imports_only_the_code_plane_and_the_core`).
- A subject's cursor names never change: a rolling upgrade's previous build reads and
  writes the same ones.
- A subject writes each move as a version above the row the engine read, so a write
  made since that read is kept.

## Source entry points

- `server/code/app/anchor_follow.py`: `follow_to`, `follow`, `retry_unparsed`,
  `recheck_rows`, `catch_up`, `AnchorSubject`.
- `server/code/app/anchor_reads.py`: `RepoReads`, `MirrorLimits`, `Cursor`.
- `server/code/domain/anchor_rows.py`: `FollowRow`, `Move`, `FileRead`.
- `server/memory/app/code_link_recheck.py`: `MEMORY_LINKS`, the memory link recheck.

## Related

- [Memory architecture](memory-architecture.md), [code index architecture](code-index-architecture.md).
- [Memories linked to code](../concepts/memory.md#memories-linked-to-code).
