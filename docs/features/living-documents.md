# Living documents

A knowledge document that names code with [anchors](./knowledge.md#code-anchors) keeps
track of that code: when a trunk commit changes it, Loom marks the section, and every read
of the section says so. This page covers what a reader is told: the fields of a search hit
and of `knowledge.get`, the note, how a stale section ranks, what a caller who cannot read
the repository sees, and where the text is fixed. Needs the anchor worker, on by default
(`LOOM_CODE_DOC_ANCHORS_ENABLED`), and the repository in the
[code index](./code-index/repositories.md).

## What a search hit says

Each `knowledge.search` hit, and each knowledge hit of `loom_search`, carries the state of
the code its section describes:

| Field                | What it holds                                                                                                                                                                                               |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `code_state`         | The worst state of the section's code: `fresh`, `moved`, `changed`, `unresolved`, `missing`, or `unknown` when Loom could not check its repository or read its marks; empty when the section tracks no code |
| `code_changed_since` | The commit that put `code_state` at `changed`, `unresolved` or `missing`                                                                                                                                    |
| `code_rev`           | The commit the worst anchor was anchored at                                                                                                                                                                 |
| `code_moved`         | The anchors whose code is now at another path or name                                                                                                                                                       |
| `stale_anchors`      | Every anchor of the section that left fresh: `declared`, `channel`, `state`, `change_kind` (`signature` or `body`), commits, author, and where the code is now (`place`)                                    |
| `text_owner`         | Where the document's text is changed (below)                                                                                                                                                                |
| `stale_note`         | One sentence: what changed, from which commit, what to check and where to fix the text; empty when nothing applies                                                                                          |

The names and meanings of `code_state`, `code_changed_since` and `code_moved` are those of
[memory hits linked to code](../concepts/memory.md#memories-linked-to-code). A section
tracks code through a name it cites (`` `charge` ``, `#charge`, `src/billing.py#charge`)
or a file whose names it cites. A glob, such as `paths: src/billing/**`, tracks no file's
content: a section anchored only by globs carries no code state while they match files,
whatever those files do. Once every file a glob matched is gone, what it anchors reads
`missing`.

A hit on a section whose cited function's body changed reads:

```json
{
  "source_uri": "docs/billing.md",
  "section_path": ["Billing"],
  "code_state": "changed",
  "code_changed_since": "08764caab60c51d2e4f3a1b0c9d8e7f6a5b4c3d2",
  "stale_anchors": [
    {
      "declared": "src/billing.py#charge",
      "channel": "inline",
      "state": "changed",
      "change_kind": "body",
      "change_readable": true,
      "place": {
        "path": "src/billing.py",
        "name": "src.billing::charge",
        "start_line": 1,
        "end_line": 2
      }
    }
  ],
  "text_owner": { "kind": "loom" },
  "stale_note": " (code_state=changed) (the code this section describes changed: `src.billing::charge` (body), anchored at 3f2a47067122, changed in 08764caab60c; check the code before relying on it; fix it with knowledge.upsert)"
}
```

The note starts with a space so a client can append it to the hit's line, as the MCP tool
does. It is a field as well as text, because a client that reads only a tool's structured
content never sees the rendered text.

The answer's `code_note` holds what a reply says once: that a code state describes the
repository as indexed, not the caller's checkout, and, when a repository document's
section is marked, that a mark a branch already fixes clears at the merge. A
`loom_search` lean result keeps the first two `stale_anchors` of a hit and counts the rest
in `stale_anchors_more`: the note already names what changed.

## Where the text is fixed

`text_owner.kind` says where a fix goes, and the note's last clause says it in words:

| `kind`       | The document is                           | The note says                                       |
| ------------ | ----------------------------------------- | --------------------------------------------------- |
| `loom`       | text written to Loom                      | fix it with `knowledge.upsert`                      |
| `repository` | a repository's Markdown file Loom mirrors | fix `repo_path` in `repo_name` and commit           |
| `source`     | a copy a source sync writes               | fix it at the source (`source_name`, `source_link`) |
| `file`       | an ingested upload                        | upload a new revision                               |

A repository document also carries `repo` (the id), `repo_name` (the trunk code
namespace, the name `--repo` takes), `repo_path` and the file's `link`.

## How a stale section ranks

In relevance order, a hit on a section with an open mark that ranks it lower moves below
the next `LOOM_MEMORY_SEARCH_CODE_CHANGED_PLACES` fresh hits (3 by default), as a memory
hit with changed code does. Both hits stay in the answer: with a stale and a fresh section
that match a query equally, the fresh one comes first. A hit placed by an exact key never
moves, and a stale hit never moves past a `noise` hit (a section of open questions or
undecided notes). An order by date moves nothing. A body change that a repository labels
instead of demoting (`code.repo.set_documents` `body_marks: label`) and a `moved` part do
not move the hit.

`context.pack` places the passage of a section an open mark ranks lower below its fresh
peers and leads it with the hit's note. `knowledge.synthesize` gives the model the first
passage of each such section led by a line that says what changed, and answers each cited
chunk's `code_state` in `cited_chunks`.

## A caller who cannot read the repository

Anchors carry code details of a repository. A caller who reads the document but not the
repository's trunk code namespace is told that the section may be stale and nothing of
the change:

```text
 (code_state=changed) (may be stale: the code this section describes changed since it was written; treat it as unverified, or ask someone who can read the repository)
```

Each of their anchors has `change_readable: false` and no commit, author, place or former
place; `code_changed_since` and `code_rev` are empty. `declared` stays: it is the
document's own text. A section anchored in two repositories shows the parts of the one
the caller reads in full and the other's redacted, and the mark's commits only to a
caller who reads both. Where a sentence names a repository to such a caller, it names it
as the document declares it (its `loom-repo:` value or its tag), never by an id the
document does not hold.

## When Loom cannot check a repository

A section in a repository that is not checked reads `unknown`, never `fresh`: the anchor
worker is off, the repository is not indexed, this replica has no mirror of it, its passes
fail, its first reconcile has not finished, or its checks trail the indexed head
([check state](../architecture/living-documents.md#marks-episodes-states-and-the-fetch-unit)).
When the marks cannot be read, the search still answers, every hit's code reads
`unknown` and the answer's `degraded` names `marks_unread`.

## Reading a document with `knowledge.get`

`knowledge.get` answers, for the document now:

- `text_owner`, as on a hit.
- `write_note`, one line on how to change it. For text written to Loom it names the
  revision to send ([writing over the revision you read](./knowledge.md#writing-over-the-revision-you-read)):

  ```text
  send expected_revision: 3 when you write this document
  ```

  For any other document it says where the text is owned:

  ```text
  edit docs/billing.md in code-billing and commit; if you are not working in that repository, tell the user
  ```

- `stale_sections`, every open mark of the document, the document level first, then in
  section order. Each names its `section` and `section_path`, its `state`, whether it
  ranks the section lower (`demotes`), its `parts` (each as in `stale_anchors`), the
  first and latest commit and author, its `note`, its `trust` class (`possibly_stale`,
  `code_changed_body`, `code_moved` or `back`), and `line`, the line of the section's
  heading in the text answered. A caller who cannot read a repository of the mark gets
  `change_readable: false` and a `cannot_check_note` naming who can check it. The list
  is empty when the document has no open mark, and null when Loom could not read its
  marks (the answer's `degraded` names `marks_unread`).

The three fields are null on a read with `known_as_of` or `revision`: they describe the
document now.

## Repository documents are edited in their file

A repository's Markdown file that `code.repo.set_documents` mirrors as a document is
changed in the file. `knowledge.upsert` or `knowledge.add` of new text to it answers
**423** `LOCKED` with `reason: "mirrored_from_repository"`, `repo` and `repo_path`, and
stores nothing:

```text
repo-doc:0a1b2c3d4e:docs/billing.md is mirrored from docs/billing.md in code-billing; edit that file and commit (if you are not working in that repository, tell the user). The mark clears when the commit reaches trunk; never confirm a section you changed in an unmerged branch.
```

A `knowledge.bulk_add` entry for such a document answers `refused` with `code: LOCKED`
and `reason: mirrored_from_repository`, and the other entries are stored. A
`knowledge.ingest` of one answers the same 423 and queues no job; a job queued before the
document became a repository's fails with `mirrored_from_repository` before it is parsed,
or when it publishes. A change without new text (`knowledge.update_metadata`, a delete, a
move, a restore) is allowed; the next mirror pass writes the file's text again.

## Related

- [Code anchors](./knowledge.md#code-anchors): declaring anchors and what a write answers.
- [Markdown files as documents](./code-index/repositories.md#markdown-files-as-documents).
- [Unified search](./unified-search.md#loom_search): the knowledge section of `loom_search`.
- [Living documents architecture](../architecture/living-documents.md#reads-notes-ranking-and-privacy):
  the reads, the redaction point and the review of write routes.
