# Living documents

A knowledge document that names code with [anchors](./knowledge.md#code-anchors) keeps
track of that code: when a trunk commit changes it, Loom marks the section, and every read
of the section says so. This page covers what a reader is told: the fields of a search hit
and of `knowledge.get`, the note, how a stale section ranks, what a caller who cannot read
the repository sees, where the text is fixed, and which sections describe a file. Needs
the anchor worker, on by default (`LOOM_CODE_DOC_ANCHORS_ENABLED`), and the repository in
the [code index](./code-index/repositories.md).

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

The [framework retrievers](./integrations/frameworks.md#langchain) put a hit's
`code_state`, `stale_note` and `use_guidance` into the metadata of the document they
return for it, each only when the hit carries it, so a program built on LangChain,
LlamaIndex, DSPy or the Python Google ADK service sees the stale signal too.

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

## What a write answers about marks

`knowledge.add`, `knowledge.upsert`, `knowledge.delete`, `knowledge.update_metadata` and
each written `knowledge.bulk_add` entry answer two lists:

- `marks_cleared`: each mark the call settled, with the anchors it closed (`parts`, as
  the text declares them). A write that changes a marked section's text, its anchor
  declaration, removes the section or deletes the document settles them.
- `marks_open`: the document's marks still open after the call, with their open anchors.
  A write that changes another section leaves the mark open and lists it here.

Each entry names the `mark_id`, the `section` address (`""` for the document level) and
the `cause`.

## Confirming a section still holds

When the code changed but the section still describes it, confirm it instead of
rewriting it: `knowledge.update_metadata` with `confirm`, one entry per section, each
with the commit you read (the mark's `latest_commit`, full or 7 or more hex
characters), and a `note` that says why the text still holds:

```json
{
  "source_uri": "doc://billing.md",
  "confirm": [{ "section": "Refunds", "seen_commit": "a1b2c3d4e5f6" }],
  "note": "refund still takes the amount in cents; only its logging changed"
}
```

`section` is the section's address as a read serves it: its heading, or the heading
path joined with `" > "` (`" › "` accepted), with `[2]` for a second same-named sibling,
or `""` for the document level. The confirm closes the mark `confirmed` with the note, and
settles each of its anchors: one whose code moved or changed is anchored again where
the code is now, one whose code is missing or no longer resolves is muted until its
declaration changes. The answer carries `confirm_results`, one per entry in order
(`cleared`, `conflict`, `skipped` or `not_open`, the `mark_id` and the mark's worst
`state`), and `marks_cleared` and `marks_open` as above.

The confirm is all or nothing:

| Case                                             | Answer                                                                                                                                                                                                                |
| ------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The code changed again since the commit you sent | `outcome: "conflict"`, the entry's `latest_commit`, and a `note`: `Not confirmed: Refunds changed again in a1b2c3d4e5f6. Read that change first.` Nothing of the call is stored, the title or tags it sends included. |
| An agent sends no `note`                         | 422 `VALIDATION_FAILED`, reason `note_required`                                                                                                                                                                       |
| An address names no single section               | 422, reason `section_unknown` with the entry's `index`                                                                                                                                                                |
| `seen_commit` is not 7 to 40 hex characters      | 422, reason `seen_commit_required` with the entry's `index`                                                                                                                                                           |
| You cannot read a repository of the mark         | 403 `AUTH_INSUFFICIENT`, reason `cannot_read_change`, naming no repository; someone who can read the change must check the section                                                                                    |
| A grant could not be read                        | 503 `BACKEND_UNAVAILABLE`; nothing is stored                                                                                                                                                                          |

On a conflict, an entry whose mark would have closed answers `skipped`: its mark stays
open, so send it again with the entry you read again. An entry whose section has no open
mark answers `not_open`. Never confirm a section that your own unmerged branch changes:
its mark clears when the change reaches trunk.

Each close records who closed it (`by`, the actor), their kind (`person`, `agent` or
`worker`) and the client: `mcp` for any call over MCP, `worker` for a write made outside
any client request (Loom's own workers and background jobs), otherwise what the client
states in `client_channel` (`dashboard`, `cli`, `cli_unattended` for a terminal-less run,
`http` when it states none). The field is hidden from MCP tools, whose calls always
record `mcp`.

## A document's history and outline

`knowledge.inspect` with `source_uri` answers `stale_history`: every episode of the
document's marks, open and closed, newest first, at most 200, with
`stale_history_more` when there are more. A closed episode carries `closed`: when, how
(`text_changed`, `anchor_changed`, `auto_anchors_off`, `confirmed`, `section_removed`,
`document_deleted`, `moved`, `scope_changed`), by whom, their kind and client, the note,
and for a text change the revision and, in a repository document, its commit and
author. Each part carries its own `closed`. `interrupted` marks an episode a write cut
off before it recorded the mark's state; a later state of the section holds. Code
details are redacted as on every read.

`knowledge.outline` serves each section's open mark on its entry (`mark`), and the marks
of the document level and of sections no entry lists in `document_marks`.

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

## Coverage: which sections describe a file

`knowledge.covering` answers the sections that describe one file or one symbol of a
repository, nearest first. Name exactly one of `path` (from the repository root) and
`symbol` (`Invoice.total`, `auth::verify`, or `src/billing/invoice.py#Invoice.total`), and
the repository in `repo` (its id, a code namespace, owner/name or remote URL). It is an
experimental op on no MCP roster: agents reach it through `loom_op`.

```json
{ "namespace": "team", "repo": "acme/widgets", "path": "src/billing/invoice.py" }
```

Each row is one section, by the nearest anchor that ties it to the file:

1. a section anchored on a symbol of the file, then one anchored on the file, then one
   anchored on a glob that matches it; among globs, the longer literal directory first
   (`src/billing/**` before `src/**` before `**/*.py`), then the fewer wildcards;
2. inside each, sections with an open mark first, then sections before the document level,
   then by title.

A section three anchors match is one row. A symbol lookup reads the definitions the index
holds of the name, at most 50 in path order (a bare name defined in two files returns the
rows of each), the names that contain them (a section anchored on `Invoice` covers
`Invoice.total`), the file anchors of their files and the globs that match those files.
When the cut leaves a definition out, the answer notes `symbol_definitions_capped`.

| Field                                        | What it holds                                                                                                                        |
| -------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `namespace`, `source_uri`, `title`           | The document                                                                                                                         |
| `location`                                   | How lines name the section: `docs/specs/auth.md › Token validation` for a repository's document, else `[source_uri] Title › Heading` |
| `section`, `section_path`, `section_ordinal` | Its address, heading path and place among siblings of one heading path; empty for the document level                                 |
| `section_sha256`                             | The section's body hash on trunk                                                                                                     |
| `anchor`                                     | The nearest anchor: as written, its channel, kind, file or glob prefix, a symbol's name and lines, and whether it tracks code        |
| `rank_class`                                 | `symbol`, `file` or `glob`                                                                                                           |
| `mark`                                       | The section's open mark, as `stale_sections` serves it; null when unmarked                                                           |
| `text_owner`, `use_guidance`                 | As on a search hit                                                                                                                   |
| `in_hook`, `not_in_hook`                     | Whether the coding plugins' file hook offers the row, and why not                                                                    |

`total` counts the readable sections before `limit` (1-50, default 10), and `checked` is
the repository's check state with its line. An unknown repository and one you cannot read
answer alike: no row, the reference echoed in `repo`, and `checked` reads `not_checked`
for the reason `unknown`. A symbol the index does not hold answers no row.

A row is read only from a live document you may read: one deleted, a copy its source
withholds, or (under the Postgres authority) one deleted at its head is neither returned
nor counted. An anchor a writer who could not read the repository declared never covers.

### Where a document must live to reach the hook

A lookup reads the documents of the repository's trunk code namespace (its own Markdown
files, when they are documents), the session namespace, and the namespaces and collections
you took up, of the kinds a knowledge search spans (`LOOM_KNOWLEDGE_SEARCH_FANOUT_KINDS`).
`namespaces` adds other readable ones to one call; each is checked as a read (403 for the
first you cannot read). Those rows say `not_taken_up`: the coding plugins' file hook reads
the first three places only.

A collection is taken up by a visit: **Take it up** in the Library (the collection's
header or its menu), or `namespace.mark_seen`. A grant someone sent counts once you opened
the collection after it. Your own personal collection (**My files**) is always taken up,
so the hook reads its documents wherever the knowledge search spans personal collections.
`collection.list` and `namespace.list_mine` answer `in_sessions` for each collection the
knowledge search spans.

The hook also leaves out a section the coding agent loads by itself, a file of the
repository it runs in that its client reads at startup (`host_loaded`: `CLAUDE.md`,
`CLAUDE.local.md` and `.claude/rules/**/*.md` for Claude Code; `AGENTS.md` and
`AGENTS.override.md` for Codex; either when the client is unknown), and a section anchored
only by a glob with no literal directory, such as `**/*.ts` (`glob_without_prefix`).

## The file hook's documents

`memory.for_file` with `include_documents: true` also answers the sections that cover the
file, in the repository the request names (the trunk of an `extra_namespaces` entry, else
the first `repo:` tag), and `rendered` ends with them after a blank line:

```text
Docs covering src/auth/token.ts (Loom):
  - docs/specs/auth.md › Token validation (describes validateToken)
    Read it in your checkout: docs/specs/auth.md › Token validation
    (code_state=changed) (the code this section describes changed: …; fix docs/specs/auth.md in widgets and commit)
  - [specs/billing.md] Billing spec › Rounding (covers src/**)
    (nearer sections are possibly stale; showing [specs/billing.md] Billing spec › Rounding)
    Amounts are rounded half to even, to the cent, before tax is added.
  2 more covering sections: loom_op knowledge.covering {path: "src/auth/token.ts", repo: "widgets"}
A mark your branch already fixes clears at the merge: don't confirm it.
```

- At most three rows print, nearest first, each with its mark's note. Only the rows the
  hook offers count (`in_hook`), and the client the request names in `X-Loom-Client`
  decides which files it loads by itself.
- The text of one section prints: the nearest whose text holds no possibly stale
  section and fits the budget, whole or not at all. Text that holds a section with a
  demoting mark never prints (for a heading with no text of its own, its subsections are
  its text); the nearest row then prints where to read it, and the text shown in its
  place says so. A section written by an agent names it on its line
  (`, by ci-bot (agent)`).
- `document_token_budget` (0-2,000, default 300) caps the part; the line that names the
  sections left out, the pointer and the branch sentence print outside it. The marks and
  the sections each print, with their line naming the ones left out, only when the budget
  keeps at least one of them. 0 prints no section and still answers `anchored_symbols`.
- A read of a repository's Markdown file prints its open marks first, under
  `Marked sections in <path> (Loom):`, then any sections that cover the file.
- Characters that render as nothing (tag characters, bidirectional controls, zero-width
  characters, variation selectors, Hangul fillers) print as `⟨U+XXXX⟩`, and inside a
  ready-to-run call as a JSON `\uXXXX` escape, so the call still runs.
- The part is read beside the memory rows within 120 ms; past that the answer carries no
  documents field and `degraded` names `memory.for_file: documents_dropped`. An unknown
  repository, one you cannot read, and a request that names none answer no documents
  field.

| Field                                                            | What it holds                                                                                                                                   |
| ---------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `documents`                                                      | The rows printed: a `knowledge.covering` row with its `line`, `short_line`, `pointer`, `note`, `text`, `substituted`, writer and checkout lines |
| `documents_header`, `documents_more`, `documents_rendered`       | The part's header, the line naming the rows left out, and the part as `rendered` ends with it                                                   |
| `documents_tokens_estimate`                                      | The part's size at four characters a token                                                                                                      |
| `document_marks`, `document_marks_header`, `document_marks_more` | The open marks of a repository document read                                                                                                    |
| `anchored_symbols`, `anchored_more`                              | The symbols of the file sections describe, with their indexed lines and blob and the line to print before an edit of each                       |
| `repository_documents`                                           | The repository's Markdown files are not documents: who may turn them on, the notice for the person and, apart, the agent's instruction          |

Every documents field is absent when empty, so a request without `include_documents` gets
the answer it got before. The MCP result leaves out the fields `rendered` already prints
and the material only the plugins print (`anchored_symbols`, `anchored_more`,
`repository_documents`).

### In the Claude Code and Codex file hook

The file hook of the [Claude Code](./integrations/claude-code.md#what-the-hooks-do) and
[Codex](./integrations/codex.md#what-differs-from-claude-code) plugins asks for the
documents on every lookup and names its client in `X-Loom-Client`. Under Cline it asks for
none: the server's table of the files each client loads by itself has no row for Cline.

- The part prints after the file's memory rows, in the same recalled-data block. A section
  prints once per session and agent context (before an edit, once in 30 minutes), and again
  when its text or its note changes; a compaction clears that.
- Before an edit the hook prints, with no request and from the file's last answer, up to
  three lines naming the sections that describe the file's symbols: first those of the
  symbols the edit names, then those whose lines it changes, then the others, and a line
  naming the sections left out. An `apply_patch` looks up its first three files and ranks
  their lines together.
- Every lookup sends the document tokens the session printed (`session_document_tokens`).
  Past 3,000, a section prints its location alone and only the short edit lines of the
  symbols an edit names or changes print, at most 40 a session.
- When the repository's Markdown files are not documents and the checkout tracks Markdown
  the client does not load by itself, the notice shows once per repository on the machine:
  under Claude Code as a message to you that the model does not see, under Codex as a line
  the agent relays, with its own instruction on the next line.

`LOOM_FILE_CONTEXT_DOCS=off` turns all of this off; the budgets are among the plugin's
[tuning knobs](./integrations/claude-code.md#tuning-knobs).

## Related

- [Code anchors](./knowledge.md#code-anchors): declaring anchors and what a write answers.
- [Markdown files as documents](./code-index/repositories.md#markdown-files-as-documents).
- [Unified search](./unified-search.md#loom_search): the knowledge section of `loom_search`.
- [Living documents architecture](../architecture/living-documents.md#reads-notes-ranking-and-privacy):
  the reads, the redaction point and the review of write routes.
