---
description: Export saved AI agent memory as readable Markdown. Preview an import into another Loom namespace and verify the copied fact and its provenance.
seo:
  title: Export agent memory as Markdown
---

# Export memory to Markdown

`loom export` writes a namespace's memories to a folder: one Markdown file per memory
with YAML frontmatter, an `index.md` per directory listing each memory with a one-line
description, and a `log.md` of changes. `loom import` writes such a folder back into a
namespace, and `loom lint` checks one offline. The folder, called a bundle below, follows
the OKF (Open Knowledge Format) v0.2 layout. The commands are client-side, over the HTTP
API. A bundle can be committed to git, diffed, reviewed in a pull request and read
offline; Loom stays the store.

The bundle is a projection, not a second store: it is regenerated from the namespace,
and an edit comes back through the ordinary write path (conflict detection, blacklist,
audit).

```bash
loom export --namespace <ns> --out ./knowledge        # render
loom lint ./knowledge                                 # offline check: exit 2 critical, 1 warnings, 0 clean
loom import ./knowledge --namespace <ns> --dry-run    # plan the write-back
loom export --out ./memory                            # every memory namespace, a folder each
loom import ./memory                                  # each folder back into its namespace
```

`loom export` and `loom import` take `--server-url`, `--token` and `--org` (default: the
token's `org` claim). The server and the token come from the flags, the environment, the
session `loom login` stored or a saved token, in the
[client commands' order](../../reference/cli.md#where-it-runs); `loom lint` needs none of
them. A single-user server (sign-in off and no other identity provider set, as Loom Lite
runs by default) takes both commands without a token, in its own org; on another server
without sign-in, a run without a token needs `--org`. An import without a token reads a
concept's `loom.org` as the target's, so a concept from another org whose namespace matches
carries no `origin:` tags. Every flag is in the [CLI reference](../../reference/cli.md).

## Export

`loom export` writes nothing to Loom. It pages every live row of the namespace (all
agents) through `memory.list`, fetches full values with `memory.bulk_get`, and writes the
planned files under `--out`, overwriting a file whose text changed. An export that read
every row (one the root index marks `loom.complete: true`) also removes the files an
earlier export wrote there that this one no longer writes, such as the file of a deleted
row: concept files, and raw chunks and session digests when it carries evidence, with the
index of a type directory that leaves empty. So a directory exported into again, such as
a git checkout, holds the namespace and nothing it no longer holds. A concept file counts
as an earlier export's only when its `loom:` block names this namespace and a memory type
whose directory holds it, and its body still hashes to its `loom.content_sha256` (or
`loom.body_sha256`; only a file with no value goes without one). So a file whose body
you write or edit by hand, a copy of an exported file with a new body included, a file in
another folder or a deeper subfolder, and a file without Loom's frontmatter stay; the
corpus digest then no longer matches, and `--prune` says so. Raw chunk and session digest
files are judged by their `loom.kind` alone, so one edited by hand is removed with its
session. `--dry-run` lists what it would remove. When a namespace holds more than the
2,000 session digests the server serves, the export says so and removes no session digest
file.

Every read of the export sends `include_per_item: false`, so the bundle holds no row whose
label carries a per-item item, no row kept for a person because it drew on one, and none
of their raw chunks, session digests or typed edges, the export's own rows included. Such
a row leaves the bundle as a deleted row does, and the summary line counts those rows the
caller's own check admits, naming no item
([rows that drew on per-item items](../../operations/okf-sync.md#rows-that-drew-on-per-item-items)).

`memory.list` serves no rejected row, so the bundle holds no file for one. A row rejected
at the source with `memory.reject` leaves the bundle as a deleted row does: the next
export that read every row removes its file, and an import of that bundle with `--prune`
withdraws its copy. A prune refuses no text, so a row whose rejection is undone at the
source is copied again once the source serves it.

The mapping lives in `server/memory/domain/okf_bundle.py` (pure functions, unit tested);
`server/cli/okf.py` is the transport and the file system.

| Memory                             | Concept                                                                                                                                                                                                                                                                                                                                                                                                    |
| ---------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `memory_key`                       | file name and `loom.memory_key`: the key's slug, capped at 160 bytes, with a `-<hash>` of the key and row id when another key holds that name or it is a bundle file's (`index`, `log`, `README`, `AGENTS`, in any case) or a Windows device name (`nul`, `con`, `com1`)                                                                                                                                   |
| `memory_type`                      | directory (the type's lowercased slug, capped like a file name; `type-<slug>` for `evidence`, `digests`, `staging`, `node_modules`, a bundle file's full name (`index.md`, `log.md`) or a Windows device name such as `nul`) and `type`: `semantic` → Fact, `procedural` → Procedure, `preference` → Preference, `episodic` → Event, anything else title-cased                                             |
| value                              | body: text as is, JSON as a fenced block                                                                                                                                                                                                                                                                                                                                                                   |
| `tags`                             | `tags`                                                                                                                                                                                                                                                                                                                                                                                                     |
| agent and `created_at`             | `generated: {by: "agent:<agent>", at}`                                                                                                                                                                                                                                                                                                                                                                     |
| live `verified_by` / `verified_at` | `verified: [{by, at}]` (human and process attestations only)                                                                                                                                                                                                                                                                                                                                               |
| `status`                           | `active` → `stable`, `conflicted` → `draft`, anything else → `deprecated`                                                                                                                                                                                                                                                                                                                                  |
| `expires_at`                       | `stale_after`, a review-by date                                                                                                                                                                                                                                                                                                                                                                            |
| `source_resource_id`               | `sources: [{resource}]`                                                                                                                                                                                                                                                                                                                                                                                    |
| `pinned`                           | `loom.pinned: true`, on a pinned memory that is `active` or `conflicted` only: a retired row's pin guards nothing                                                                                                                                                                                                                                                                                          |
| `files`                            | `loom.files`, the repository files the memory is about; left out when it names none                                                                                                                                                                                                                                                                                                                        |
| everything Loom-specific           | the `loom:` block, including `source_class`, `sensitivity`, `superseded_by`, `valid_to` and `content_sha256`, with `body_sha256`, the hash of what a reader gets back from the body, when that differs: the body drops a value's outer whitespace and writes line breaks as `\n`, and a reader strips a value's own leading `# <title>` line or `# Related` section and reads a fenced JSON string as JSON |

**Links.** Edges someone authored (the namespace's typed `memory.link` edges, read with
`memory.export_evidence kind=edges`, and the `supersedes` chain a superseded row implies)
are written as authoritative frontmatter `relates_to: [{path, kind}]` and mirrored in the
body's "Related Concepts" section. Shared-entity links follow, capped and symmetric, so
the bundle has a graph a validator can walk. Concepts that link to nothing remain orphans,
and the CLI reports them rather than hiding them. An export that read every row and every
typed edge marks the root index `loom.links_complete: true`: such a bundle also says
which links the namespace no longer holds, and an import with `--prune`
[retracts the ones it wrote](#links-that-left-the-bundle).

**Provenance travels.** The `loom:` block carries the row's provenance tier so a round
trip cannot turn an inference into a first-hand fact.

| Flag                   | Effect                                                                                                                                                                                                                                                                                                                                                                                                |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--include-high`       | also export `sensitivity: high` rows, the raw chunks and digests linked to them, and raw text that holds a high shape (a credential, card number, SSN or stated PIN); the server audits each released item; `memory.bulk_get` does not serve a `high` row past its retention window, so it is named and left out. Off by default: a mirror repository is a wider audience than the namespace's grants |
| `--no-evidence`        | concepts only; skip the raw chunks (`evidence/`) and session digests (`digests/`) the bundle carries by default                                                                                                                                                                                                                                                                                       |
| `--no-links`           | skip the typed edges (shared-entity links are still written); the bundle is not marked `loom.links_complete`, so an import of it with `--prune` retracts no link                                                                                                                                                                                                                                      |
| `--include-tombstoned` | also export soft-deleted rows, as `status: deprecated`; one the list does not carry in full (a value past the preview, or a `high` row under `--include-high`) is named and left out                                                                                                                                                                                                                  |
| `--own`                | only what this Loom wrote itself: no row or typed link an import wrote, and none of the evidence that belongs to one ([own rows](#own-rows)); refused with `--include-tombstoned`                                                                                                                                                                                                                     |
| `--limit N`            | at most N most-recent rows (smoke runs)                                                                                                                                                                                                                                                                                                                                                               |
| `--title`, `--dry-run` | the root index title; plan without writing                                                                                                                                                                                                                                                                                                                                                            |

### Own rows

`loom export --own` writes only what this Loom wrote itself. It is the export of a
machine that
[exchanges memory with another through a folder each](../../operations/okf-sync.md#two-machines-that-both-write).
It reads the namespace as any export does, every row and the `memory.keys` comparison,
so `loom.complete` and `loom.links_complete` mean what they mean in any export, and it
takes the time and the requests of an export of every row. It then plans the bundle
without what an import wrote:

- **Rows.** A row is a copy when its `source_trace` starts with `okf:`, the mark every
  import writes. A copy that was set aside or moved keeps the mark. Neither
  `source_class` nor the agent decides: a row taken from a curated document is `imported`
  too, a copy can declare `derived`, and an import without `--agent` writes under each
  row's own agent. A row written with `memory.set` under an import's agent carries its
  writer's trace, so it is this Loom's own.
- **Raw chunks.** A chunk an import wrote carries the mark as its `source_url` and stays
  home, as every chunk `memory.import_evidence` writes does. So does a chunk whose
  `source_url` is exactly `okf-import`, the source some stored imported chunks carry,
  which the evidence export names `imported`. So does every chunk of a `memory.set:`
  session, the chunks `memory.set` derives from a long value, a copy's value included:
  the importing Loom derives them again when it writes the row.
- **Session digests.** A digest repeats the rows it was built from: those under its own
  agent, user and session at the keys its `derived_from` names. The export writes it
  only when each of them is a row this Loom wrote, and a digest that names no row stays
  home. An import stores a digest only beside the rows of its own session, so in the
  exchange, whose copies land in session `-`, the other machine stores the digest of
  the default session of rows with no user, and none of a named session
  ([what a run changes](../../operations/okf-sync.md#what-a-run-changes)). A machine
  that stores that digest no longer exports its own digest of the default session,
  because the evidence export reads one digest for each session id.
- **Links.** A typed link is written only between two rows of the bundle, as in any
  export, so a link between a row this Loom wrote and a copy stays on this machine. A
  link an import wrote, whose explanation starts with `okf bundle: `, stays home too.

The summary line ends with the number of rows left out, also when it is zero, and a
line follows when evidence or a link was left out:

```text
wrote 12 concepts, 3 raw chunks, 1 session digests, 4 typed edges read to dev-a/NS (0 new files, 2 changed, 23 unchanged, 0 removed), 160 rows left out as copies (--own)
  --own left out 14 raw chunk(s) an import wrote or memory.set derived from a value, 2 session digest(s) not built from this Loom's own rows alone, 1 typed link(s) an import wrote
```

`--own` with `--include-tombstoned` is refused before any read (exit 2): a deleted row
carries the trace of its removal, so nothing says whether an import wrote it. `--limit`
counts the rows read, copies included. An own export into a folder that holds an export
of every row removes the copies' files, as any export that read every row removes the
files it no longer writes.

## Lint

`loom lint DIR` reads the bundle directory and nothing else: no server, no ClickHouse,
no network. Each finding carries an id, a path, a message and a severity
(`server/memory/domain/okf_lint.py`).

| id                              | Severity | Means                                                                                                           |
| ------------------------------- | -------- | --------------------------------------------------------------------------------------------------------------- |
| `frontmatter`                   | critical | a concept has no frontmatter, unparseable YAML, an empty `type` or a `tags` value that is not a list            |
| `required_keys`                 | critical | `title`, `description`, `loom.memory_key` or `loom.memory_type` is missing                                      |
| `relates_to`                    | critical | an edge is malformed or its `.md` target does not exist in the bundle                                           |
| `index_missing` / `okf_version` | critical | a directory with concepts has no `index.md`; the root index declares no `okf_version`                           |
| `staging`                       | critical | a `staging/` directory exists; staging never answers                                                            |
| `type_directory_mismatch`       | warning  | `loom.memory_type` disagrees with the folder the file sits in                                                   |
| `pointer_unmounted`             | warning  | a `relates_to` path is a `loom://org/namespace/key` pointer to a concept outside the bundle                     |
| `unknown_relation`              | warning  | a `relates_to` kind outside Loom's canonical verbs                                                              |
| `edited_since_export`           | warning  | the body hashes to neither `loom.content_sha256` nor `loom.body_sha256` (a concept or raw chunk edited by hand) |
| `derived_needs_confidence`      | warning  | `source_class: derived` at confidence 1.0: an inference written as a fact                                       |
| `high_sensitivity_present`      | warning  | a high row (`loom.sensitivity: high` or the `sensitivity:high` tag) travelled                                   |
| `index_listing`                 | warning  | a concept its directory index or the root index does not list                                                   |
| `drift`                         | warning  | the root index's `loom.corpus_digest` no longer matches the concept files                                       |
| `orphans`                       | info     | concepts that link to nothing and are linked from nothing (a property of the data, not a defect)                |

Exit codes follow what a compile step needs: **2** on any critical finding, **1** on
warnings only, **0** clean. `--strict` makes warnings exit 2 as well (orphans stay
informational); `--json` prints the machine-readable report.

**The corpus digest.** When the root `index.md` carries `loom.corpus_digest`, the lint
recomputes it: take the concept files only, sort them by bundle-relative path, append each
file's SHA-256 hex digest with no separator, and SHA-256 that string. A mismatch is the
`drift` warning, naming how many concept files the tree holds against what the index says.

### Check a bundle from another tool

Read `okf_version` in the root `index.md`. Loom exports v0.2. To check format
conformance, follow the rules for the declared version, such as the
[OKF v0.3 specification](https://github.com/open-knowledge-format/open-knowledge-format/blob/527e81aff55992be21507e97004286789126f88c/SPEC.md).

`loom lint` checks for a version declaration and the fields Loom needs. A
Markdown concept can conform to its format and still raise `required_keys` if it
lacks `loom.memory_key` or `loom.memory_type`. Map the concepts you intend to
import to stable keys and memory types, then [preview the import in an empty test namespace](#test-agent-memory-portability).

## Import

`loom import DIR --namespace NS` lints first and refuses a bundle with critical findings
unless `--force-import` (`--no-lint` skips the gate). It then writes each concept through
`memory.set`, subject to conflict detection, the blacklist and the audit log. Without
`--agent`, each row comes back under the agent, user and session the concept records
(`loom.agent`, `loom.user_id`, `loom.session_id`; `okf-import` for a concept that names
no agent). With `--agent`, every row is written under that agent, and under `--user-id`
and `--session-id`, or each concept's own session with `--keep-sessions`; those three
flags need `--agent`. The actor is the token's subject, or none without a token.
Afterwards it re-creates `relates_to` edges with `memory.link` (`--no-links` skips this),
each with an explanation that starts `okf bundle: ` and names the concept file that carries
the edge.

A folder whose own `index.md`, if any, declares no `okf_version`, but whose folders have
an `index.md` that does, is read as one bundle per folder: `loom import DIR` writes each
into the namespace the folder is named for, and `--namespace NS` imports only `DIR/NS`.
With `--prune`, an empty namespace folder is pruned like any other: its name is one the
export listed, so it is a namespace with no rows left. That is the layout `loom export`
without `--namespace` writes, and `loom lint DIR` checks each folder of it (with
`--json`, one document keyed by namespace).

Before writing, the import reads the live rows and pending proposals it may write (the
`--agent` identity's, or every writer's without it) and skips every concept whose row
already holds what the write would send: the value (`content_sha256`), type, tags,
confidence, `valid_at`, `valid_to`, the source resource (`sources:`, the row's
`source_resource_id`), `source_trace` and `source_class` (the declared class, else
`imported`), and, when the bundle carries them, the entities, the pin and the files
(in any order and case). The
[tags the server owns](../../concepts/memory.md#how-the-state-is-stored) are compared on
neither side, because the target drops them from a write and keeps its own: a copy carries
no record status or set-aside from the source, and no `decision:owner:` or
`decision:maker:` tag. A `procedural` concept whose value is not a procedure body counts
as unchanged on the `semantic` row tagged `retyped_from:procedural` that the target stores
for it. A row no import wrote (its `source_trace` is not `okf:`), such as the source row
when a bundle comes back to the namespace it was exported from, is compared without the
import's own marks: its trace, the `imported` class that trace implies and the `okf:`
tags, and its value also counts as unchanged when the file's body is the one the export
wrote, though it could not carry the value exactly (outer whitespace, the value's own
`# <title>` line). So an unedited round trip writes nothing, and an edited concept
rewrites its row, as `imported` with the importer as actor, with the value as the file
reads (without the outer whitespace, the leading `# <title>` line or a `# Related` section
the value held; the earlier version stays in `memory.history`). Edits that travel only as
`okf:` tags or a removed class (a changed `status` or `stale_after`, dropping a declared
`source_class`) are not compared on such a row.

A row no import wrote that Loom changed after the export (its `updated_at` later than the
file's `loom.updated_at`) is not written, so the import does not undo that change: it
names the file and exits 1. Keep any edit of that file, export again (the export rewrites
it) and re-apply the edit. A supersession, a conflict flag or a verification leaves
`updated_at` as it was, so it does not count.

A rejected row no import wrote counts only when its value is also not the one the export
recorded (`loom.content_sha256`): a row edited in Loom and then rejected. `memory.reject`
and a mark set with `decision.review` move `updated_at`, so the time alone would count
every row rejected since the export; a rejected proposal keeps the `updated_at` of its
last write, and the same two conditions decide for it. An edit that left the value as it
was, such as other tags, is not seen on a rejected row. No export writes a rejected row
or a pending proposal, so exporting again does not rewrite the file, and the run's line
says so. Two things end the failure. One is removing the file. An export into the same
directory that read every row removes it itself while its body is the one an export
wrote; a file edited by hand stays. The other is having the
row [served again](#a-copy-rejected-at-the-target) (a reopen that a review then accepts,
or, for a decision, a withdrawn mark) and then exporting again, which rewrites the file:
keep any edit of the file before that export and re-apply it after. A pending proposal no
import wrote that changed after the export, such as that row once it is reopened, is not
written either, and its line says to remove the file, or to have a review accept the row
and then export again and re-apply the edit.

A concept whose copy was rejected at the target is skipped while the bundle holds the same
text: [a copy rejected at the target](#a-copy-rejected-at-the-target). A concept whose text
was deleted at the target is skipped, not failed:
[a text deleted at the target](#a-text-deleted-at-the-target).

A row an import wrote (an `okf:` trace) is the bundle's copy: the next import puts the
file back over an edit made to it in Loom that keeps the trace (the dashboard's edit,
`memory.apply`). A `memory.set` gives the row the writer's trace, after which it is a row
no import wrote.

An import adds pins and never removes one. `loom.pinned: true` pins the row it writes; a
file without that mark leaves a pinned row pinned, and when its text differs from the
row's, the target refuses it (409 `PINNED_CONFLICT`) and the run counts it as failed. A
memory unpinned and then edited at the source fails that way on every run until an admin
runs `memory.unpin` on the copy. So does a new or changed text close to a pinned copy
under another key. When the target row already holds the concept's text and pin, and the
refused change is to other fields such as its tags, the run prints
`skipped <path>: a pinned memory refuses the change to its metadata`, counts the concept
as unchanged and does not fail.

Concepts that pin are written after the others, because a
[pinned row refuses](../memory/conflicts-and-refusal.md#pinned-facts) an unpinned row of
its key and a close text under another key. Two kinds of concept are written after the
pins, so that none takes the place of the pinned row it repeats:

- The source's duplicates (`loom.status: duplicate`). The target merges a duplicate with
  the pinned row's text into that row and refuses one in other words. The run counts both
  as merged, and prints `skipped <path>: a pinned memory refuses this duplicate` for a
  refused one. A refused duplicate whose text was edited since the export counts as failed.
- An unpinned concept with a pinned one's text under another key. The target merges it into
  the pinned row, or, when it belongs to another user, stores it as that user's row beside
  the pinned one. An unpinned shared row with the text that a user pinned as their own is
  still written before that pin: written after it, the shared row would merge into the
  user's.

For the same reason, shared rows are written before users' rows in each of these groups, so
a shared pin is written before a user's pin of the same text.

A pinned concept close to a live unpinned memory at the target that holds the fact in other
words is stored as a duplicate of that memory, and its pin guards nothing. Each run names it
on standard error:
`! <path>: stored as a duplicate of another memory; its pin guards nothing`.

`loom.files` replaces the row's files, and `[]` clears them; without it, a write takes the
files the text names, or keeps the row's when it names none. When the body was edited after
the export, the files its text names are added to the list, so to drop a file, edit
`loom.files`.

The first mapping in a concept's `sources:` list sets the row's source resource when it
names a `resource`; later ones are not read, and an entry that is not a mapping is skipped.
A concept whose first mapping names none, or that has none, is sent once over a row that
holds a source, which then holds none.

The import skips edges that are
already live, and counts and skips a self link (both ends one key), which `memory.link`
refuses (422 `SELF_LINK`). Concepts that land on the same row (with `--agent`, one key
exported for several writers) are written once: the most recently updated wins.
Re-sending an identical row would count as a reinforcement, which is why the import skips
a concept when the rows it read already hold what the write would send. A concept that a
run sends and that the next run's reads still do not show that way is sent again. Among
them:

- a concept the target merges into another key, which is sent again on every run (counted
  as merged) and reinforces that row once: the merge records one `evidence` event on the
  row under the import's agent while that agent has none there, and a later run under that
  agent records none ([limits](#limits)); that row takes no pin from a pinned concept, and
  each run names the file and the key on standard error;
- a duplicate at the source that a pinned row at the target refuses, which is sent again on
  every run (counted as merged);
- a concept whose changed metadata a pinned row at the target refuses, which is sent again
  on every run (counted as unchanged);
- a concept whose [text was deleted at the target](#a-text-deleted-at-the-target), which
  is sent again on every run and refused.

A concept the target stores as a proposal is not among them. While the proposal is pending
and holds what the write would send, each run counts the concept as unchanged, sends
nothing and names its key again among the writes that wait for an administrator. A pending
proposal whose concept changed in the bundle is sent as a proposal (`proposed`): it then
holds the new content, is counted as stored as a proposal and still waits. Both hold for
every caller, also one the review rule does not cover (a person, or anyone once the rule
is off): only `memory.proposal_decide` moves a fact out of its trial, and the target
refuses a write that would serve a proposal without that decision. A concept whose
proposal an administrator rejected is not proposed again while the bundle holds the same
text: [a copy rejected at the target](#a-copy-rejected-at-the-target).

The last line counts the target rows written, stored as proposals, unchanged, merged and
failed, and the concepts refused by a previous deletion or rejected at the target. A
concept the target refuses because a [required regression
suite](../../architecture/regression-suites.md#a-batch-write) covers its key prints its
path, the suite and the content hash to record results under; it is counted as failed,
and the last line adds how many were "refused by a required suite".

`source_trace` is `okf:<path inside the bundle>`, so where the bundle sits on disk does
not change it: each run can export to a fresh directory.

The bundle's `evidence/` and `digests/` are written back through `memory.import_evidence`
(`--no-evidence` skips them). The importing server embeds again every chunk and every
digest an import sends, changed or not: a scheduled import passes `--no-evidence`.
A raw chunk is stored with the mark a concept carries in its `source_trace`, as its
`source_url`: `okf:<path inside the bundle>`, such as `okf:evidence/sess-a/00000.md`.
The mark takes the place of the `source_url` the chunk's file holds, so the copy does not
keep the value the chunk had where it was written, and an export of the importing Loom
writes the mark in the chunk's file. Every import writes every chunk of its bundle, so a
bundle that comes back to the namespace it was exported from marks that namespace's own
chunks too: pass `--no-evidence` to leave them as they were written.
Each evidence and digest file names the class of its text in its `loom:` block, for a
reader of the bundle: `source_class: ''` for text written in Loom, and `imported` for text
copied from outside Loom, as the export read it from the memories the chunk or digest is
linked to ([provenance](../provenance.md#copied-text-reaching-a-model)). A chunk or digest
linked to no memory is named `imported`. The import does not send the class, and the
server ignores one an item names: it stores every chunk `memory.import_evidence` writes,
from `loom import` or any other caller, with a `source_url` that starts with `okf:`,
which reads as imported and which an own export leaves home. It keeps one that starts so,
such as the mark, and stores any other behind `okf:` (`okf:transcript:sess-a`,
`okf:curated_doc://handbook`); a chunk sent with none is stored as `okf:import`. A digest is
stored only where it repeats the current text of the rows it names, so it is as copied as
those rows.
The chunks take the label of what the importing request's runs read
([labels](../../architecture/labels.md#evidence-imports)); the bundle names no label of its
own. `loom export` and `loom import` are separate runs, so an import carries the export's
label only when one bot's token makes both calls: when the import's run recorded nothing,
the reads that token made within `labels_token_run_window_s`, the export's among them,
label the chunks, which are then stored for the restricted namespace's readers alone. A
person's run labels the chunks only in a target that labels people's writes. An import
whose runs read nothing stores its chunks for every reader of the namespace, and chunks
drawn from restricted documents' per-item reads are refused.
A token pinned to a user restores concepts, chunks and digests under that user.
For a bundle with concept links, use `--no-links` because comparing those links requires
access to the whole namespace. Naming a different user with `--user-id` fails. Without a pin or an explicit user, a raw
chunk keeps its file's `loom.user_id`. When several chunks share a session and index,
the export adds a numeric suffix to each extra file so each keeps its own links.

A session digest travels with its rows, into a session the target did not write in. The
importing Loom stores a digest only where it finds the rows the digest repeats: under the
agent of the call, the user the token pins or the import names with `--user-id`, else the digest's own,
and the digest's session. The import sends a digest under `--agent`, or without it under
the agent its file names (`okf-import` for a file that names no agent), and only when the
digest names a row and two things hold under that agent, user and session: the import
places there every row the digest repeats, and the target holds there no row of its own,
one no import wrote. So a bundle that comes back to the namespace that wrote its rows
sends no digest of a session that namespace wrote in. An import with `--agent`
uses the default session unless told otherwise. It sends the digest of a named
session only with `--keep-sessions` or with a `--session-id` that names the session, and
the digest of a user's rows only with `--user-id` or a token pin. The evidence line counts the digests
the import did not send apart from the items the target skipped
(`0/3 session digests re-embedded by the server, 3 digest(s) not sent`), and a dry run
says how many it would not send.
A chunk or digest whose text reads as high (a credential, card number, SSN or stated
PIN), or a chunk that holds part of one cut at a chunk boundary, is written without a
vector and is not searchable
([sensitivity](../../architecture/security.md#sensitivity)).

| Flag              | Effect                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| ----------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--verify`        | re-attest concepts whose frontmatter carries a `human:` verification, through `memory.verify`, **as the importing caller**                                                                                                                                                                                                                                                                                                                                                                   |
| `--keep-sessions` | write each concept under the session in its `loom.session_id`, so a key that lived under several sessions stays several rows; `--session-id` is the fallback                                                                                                                                                                                                                                                                                                                                 |
| `--dry-run`       | plan the writes against the target's live rows and pending proposals (it reads them) without sending any write; with `--prune`, list the rows it would delete and the links it would retract                                                                                                                                                                                                                                                                                                 |
| `--prune`         | delete the rows an earlier import with this `--agent` wrote (an `okf:` `source_trace`), with the token this run sends or with none when it sends none, whose key is no longer in the bundle, through `memory.delete_version` with `withdraw_version`: the copy is withdrawn and its text is not refused, so a concept that returns to the bundle is written again; needs `--agent`; also retracts the links it wrote that are no longer in the bundle ([below](#links-that-left-the-bundle)) |

Each bundle imported into a namespace with `--prune` needs an `--agent` of its own: prune
deletes the rows of that agent with an `okf:` trace that the bundle lacks, written with
the token this run sends (or without one, when it sends none). A pending proposal is such
a row: one an earlier import wrote whose key has left the bundle is withdrawn and counted
as pruned. `--prune` refuses a bundle with no concepts (unless it is a namespace's folder
imported through the folder that holds it) and one whose concept files do not hash to the
root index's `loom.corpus_digest`, so a hand-edited bundle never drives deletes. A bundle
whose root index does not carry `loom.complete: true` is written but not pruned.
Export writes the marker only when it read every row: every row `memory.keys` reads in
one statement after the listing was listed, and every listed row came back from
`memory.bulk_get`. Never when it stopped at `--limit`, with `--include-tombstoned` (which
keeps deleted rows in the bundle), or from an older release. `memory.keys` reads the rows
the export's listing serves: no deleted row and no rejected one. Each delete goes through
`memory.delete_version` with the version the import's listing saw with an `okf:` trace,
under that exact identity: a row rewritten since, or locked with `memory.lock`, is kept.
A bundle written over an older one without removing its files no longer matches its
digest; a complete export removes them.

A prune withdraws the copy and does not refuse its text. The key left the bundle, which
says nothing about the text, so the delete carries `withdraw_version`: the target
tombstones the row, keeps its version history and records no refusal
([delete is not erase](../memory/retention-and-erasure.md#delete-is-not-erase)). A
concept that returns to the bundle is written again by the next run. A key renamed at
the source with its text unchanged is pruned under the old key and written under the new
one in the same run, which prunes before it writes. A text that must stay out of the
target is deleted there with `memory.delete` while its copy is live, or erased
([a text deleted at the target](#a-text-deleted-at-the-target)).

A target that cannot withdraw deletes nothing. One whose `memory.delete_version` does not
take `withdraw_version` answers each delete 422 `UNKNOWN_ARGUMENT`. While a target is in
a rolling upgrade from such a release, a replica on the release that takes the field
answers each delete 503 `rollout_incomplete` until every replica runs it, and a replica
still on the release before answers the 422. A run with a copy to prune counts each as a
failed prune, prints why, sends its writes as usual and exits 1; the next run against an
upgraded target prunes the copies ([guards](../../operations/okf-sync.md#guards)).
`--dry-run` sends no delete, so it does not show this refusal.
[Copying a namespace to another Loom](../../operations/okf-sync.md) runs export and
import on a schedule.

### A copy rejected at the target

A rejection at the target stands until the concept's text changes. That holds for a
proposal a reviewer rejected (`memory.proposal_decide`) and for a served copy marked wrong
(`memory.reject`). No listing returns a rejected row, so the import reads by key
(`memory.bulk_get`) each concept of the bundle that the listing did not return, and
compares a rejected copy by its text alone: the copy's `content_sha256` is the hash of the
value the write would send, or the one the file records (`loom.content_sha256`) while its
body is the one the export wrote.

While the rejected copy holds that text, the import sends nothing, whatever else of the
concept differs from the copy: its tags (a supersession or a conflict flag at the source
travels as an `okf:status:` tag, a verification as `okf:verified_by:`), type, confidence,
validity, class, entities, pin, files or source resource. That metadata reaches the target
only with a changed text, or once the copy is brought back, as below: the next run then
compares it as a live row or a pending proposal and sends the concept. The run prints
`skipped <path>: rejected at the target`, counts the concept apart in the last line
(`0 failed, 1 rejected at the target`), neither as unchanged nor as failed, does not name
its key among the writes that wait, and exits 0 when nothing else failed. `--dry-run`
prints the same line and leaves the concept out of the rows it would write.

A concept whose text changed since the rejection is sent, because the rejection judged
another text:

- Over a rejected proposal the target stores it as a proposal, which waits for a review,
  whoever runs the import. From a caller the review rule does not cover, the target
  refuses the plain write over a rejected proposal (403), and the import then sends the
  concept as a proposal (`proposed`).
- Over a copy marked wrong with `memory.reject` the target stores the write as it stores a
  new concept: served, or, from a caller the review rule covers, as a proposal that waits
  for a review.

No read tells the import which of the two the target holds, so `--dry-run` lists the
changed concept among the rows it would write and does not name its key as waiting.

One case falls outside the rule: a rejected row no import wrote that was edited in Loom
after the export is [not written](#import), as a live row in that state is not.

How a rejected copy comes back depends on what rejected it:

- A rejected proposal is reopened with `memory.proposal_decide` and `reopen`
  ([proposals](../memory/writing.md#proposals)). It waits for a review again, and each
  run counts it as a pending proposal.
- A copy marked wrong with `memory.reject` is reopened the same way and becomes a pending
  proposal too: it was served before the rejection and is served again only once a
  review accepts it. A copy of type `decision` is served again as it was when the mark is
  withdrawn with `decision.review`, by the person who made it with that operation or by a
  namespace administrator
  ([reviewing a decision](../tasks-and-decisions.md#reviewing-a-decision)).
- Either comes back with another text when the concept's text changes at the source,
  which the next run sends.

`--prune` leaves a rejected copy whose key left the bundle as it is: it deletes only rows
the target's listing returns, and no listing returns a rejected row.

### A text deleted at the target

The target refuses a text that was deleted there. The refusal is permanent
([delete is not erase](../memory/retention-and-erasure.md#delete-is-not-erase)) and does
not say who deleted the text. [Memory consent](../../architecture/memory-consent.md)
lists the removals that record it, how a later text is compared and how the target
checks the items of a call.

The import does not count the refused concept as failed. It prints
`skipped <path>: refused by a previous deletion`, counts it apart in the last line
(`0 failed, 1 refused by a previous deletion`) and exits 0 when nothing else failed. Each
run sends the write again, until the file leaves the bundle or its text no longer holds
the deleted one.

A prune is not such a deletion: it withdraws the copy and records no refusal
([Import](#import)), so a concept a prune removed is written again when it returns to
the bundle. `--dry-run` does not show a refusal, because it sends no write: it lists the
refused concept among the rows it would write.

A raw chunk or a session digest that holds the deleted text is left out the same way.
`memory.import_evidence` writes the other chunks and digests of the call and names the
ones it left out: a chunk in `forgotten_chunks` as `session_id:chunk_index`, a digest
in `forgotten_digests` as its `session_id`. The import prints the file of each, as it
does for a concept, and counts them on its evidence line, apart from the skipped and
the failed. An item left out fails no run:

```text
  skipped evidence/sess-a/00000.md: refused by a previous deletion
  evidence: 1/2 raw chunks (1 links), 0/0 session digests re-embedded by the server, 1 refused by a previous deletion
```

The id names a session and an index, not a file. Where two files of the bundle hold one
id and the target left out the chunk of one, the line names both:
`skipped one of <file>, <file>: refused by a previous deletion`.

A chunk left out gets no vector, no row and no link. Each run sends it again, until
the file the import names leaves the bundle or `--no-evidence` leaves the evidence out.

If the target does not answer within 60 seconds, the import counts every item in
the call as failed, names no file for that call and exits 1.

### Links that left the bundle

A run that prunes also retracts the links an earlier import wrote that the bundle no
longer has, each through `memory.link` with `tombstone: true`. That retracts the caller's
own row of the link and no other: a link another author also holds stays live on that
author's row. A link is retracted only when all of these hold:

- The root index carries `loom.links_complete: true`. Export writes it into a bundle it
  marks complete, when it ran without `--no-links` and the server answered every page of
  typed edges whole. When a page was answered in part or the listing ended early, the
  export of a bundle it marks complete prints why the links are not marked, and the
  export of a bundle it does not mark complete prints only the `not marked complete`
  line. With `--no-links` it prints no line for the links.
- The caller holds a live row of the link whose explanation starts with `okf bundle: `.
  The import reads its own rows with `memory.export_evidence kind=edges` and `own: true`:
  the rows the token's subject authored, less those that name a row the token does not
  read. A link made by hand carries no such explanation and stays.
- The bundle no longer has the edge.
- Both keys of the link are in the bundle or are keys of rows this run pruned. Every
  import writes an explanation that starts the same way, and the imports of one subject
  are one author, so a link with a key outside the bundle stays, and the last line counts
  it as kept. A row that left the bundle and that the prune kept (someone locked it,
  another writer wrote it, or it changed during the run) keeps its links the same way.

`--no-links` retracts none, and `--dry-run` lists each link it would retract. When no link
can be retracted, the last line says why: the bundle does not mark its links complete,
the target is a server a release behind, which does not know `own` and lists every
author's links, or the caller's own links could not be read, on which the import exits 1.
A retraction that fails is counted in the last line and the import exits 1.

`--verify` never forges an attestation. The server decides the actor from the token
(without one, the single user of a server only this machine reaches, such as Loom Lite;
elsewhere the re-attest fails); the bundle's original verifier is recorded in the memory's
tags for provenance.

## Test agent memory portability

Use two empty test namespaces to check whether a saved decision can travel to another
Loom. The namespaces can be on the same deployment for this test. Save a synthetic
fact under the key `example/review-rule` in the source, using the
[HTTP write example](../../getting-started/quickstart.md#4-first-memory-over-http).
Choose a value you can check exactly. Leave the destination empty.

Set `SOURCE_URL` and `TARGET_URL` to the server URLs. Set `SOURCE_NAMESPACE` and
`TARGET_NAMESPACE` to the respective namespace names. Use a source viewer token
(`SOURCE_VIEWER`) and a target writer token (`TARGET_WRITER`) with
[access to their respective namespaces](../../guides/tokens-and-grants.md).

```bash
bundle=$(mktemp -d)
LOOM_API_KEY="$SOURCE_VIEWER" loom export --server-url "$SOURCE_URL" \
  --namespace "$SOURCE_NAMESPACE" --no-evidence --out "$bundle"
loom lint "$bundle"
LOOM_API_KEY="$TARGET_WRITER" loom import "$bundle" --server-url "$TARGET_URL" \
  --namespace "$TARGET_NAMESPACE" --agent portability-check --no-evidence --dry-run
```

Open the concept Markdown in the bundle and check the key and value without a Loom
connection. The preview should report one row to write. Check that the key is still
absent on the destination. Then run the import command again without `--dry-run`.

Use [`memory.get`](../../reference/operations/memory.md#memoryget) on the destination
with the same key and `agent: portability-check`. Compare the returned value and check
that its `source_trace` begins with `okf:` and its `actor` identifies the importing
token's subject. Record the key, value and import result with your evaluation.

The bundle carries the saved concept. This exercise skips raw chunks and session
digests with `--no-evidence`. A bundle does not carry the source's grants, full version
history or document originals. Use the [backup and recovery plan](../../operations/backup-and-recovery.md)
to rehearse recovery of a deployment.

## Review memory in pull requests

Export the namespace into a directory in the repository that should review it. The
export writes nothing to Loom. A later export overwrites concept files whose text changed and
leaves an unchanged file alone. When it read every row, it also removes the file of a key
that left the namespace, so the pull request diff is the memory that changed, deletions
included. See [Import](#import).

```console
$ loom export --namespace local --out memory-bundle
```

A concept file has YAML frontmatter (`type`, `loom.memory_key`) and the fact as the
body. Edit or delete files in the branch, then import. A dry run writes nothing.
`--no-evidence` skips raw chunks and session digests. With one file of such a bundle
edited, the import lints the bundle first (the edit and the digest it changed are
warnings), lists the row it would write, and writes that row back under its writer:

```console
$ loom import memory-bundle --namespace local --dry-run --no-evidence
lint — root=memory-bundle concepts=8 evidence=0
WARNINGS (2):
  [edited_since_export] fact/deploy-rule-3.md: body hashes to neither loom.content_sha256 nor loom.body_sha256 (edited after export)
  [drift] index.md: loom.corpus_digest 46521923250a… ≠ tree 43d5771e7f51… (8 concept files, root index says 8)
INFO (1):
  [orphans] : 8 concept(s) link to nothing and are linked from nothing: fact/deploy-rule-1.md, fact/deploy-rule-2.md, fact/deploy-rule-3.md, fact/deploy-rule-4.md, fact/deploy-rule-5.md …
ok — warnings only
  fact/deploy-rule-3.md → fact:deploy-rule-3 tags=['okf:type:Fact', 'okf:status:draft']
dry run: 1 of 8 rows (7 unchanged), 0 raw chunks and 0 session digests would be written to namespace local, 0 typed edges would be linked (0 unchanged)
```

The import without `--dry-run` prints the same lint report, then:

```text
8 rows from the bundle into namespace local: 1 written, 7 unchanged, 0 failed (0 flagged conflicted, 0 awaiting a conflict verdict, 0 re-attested as caller), 0 typed edges linked (0 unchanged)
```

The row written is then the bundle's copy: a later import puts its file back over an
edit made to it in the dashboard ([Import](#import)).

`--prune` deletes rows an earlier import with the same `--agent` wrote whose key has
left the bundle, and retracts the links that import wrote that have left it
([which ones](#links-that-left-the-bundle)). It needs `--agent`, and a bundle whose
root index is not marked complete is written and not pruned. The flag table is in
[Import](#import). Run the bundle's lint in CI so a pull request fails when a concept
file breaks the rules. The workflow is in [CI gate](#ci-gate).

A row with `sensitivity` `high`, and a row whose sensitivity the export could not
read, stays in the database. The export names the count:

```text
1 row(s) with sensitivity=high, or no known sensitivity, stayed in the database (--include-high exports them)
```

`--include-high` puts those rows in the bundle. Leave it off for a repository more
people can read than the namespace's grants.

## Keep memory in a git repository

`loom export` without `--namespace` writes every memory namespace listed for the caller
into a folder of its name under `--out`: for an org admin, every namespace of the org but a
restricted one it holds no grant on; else the namespaces the caller holds an active role
on (a token scoped per namespace, its own; a `*` claim is not listed, so such a token
exports its granted namespaces). For an org admin that includes every member's private
namespaces, so check who can read the repository first. Without a token, on a single-user
server such as Loom Lite, the listing is every memory namespace registered in the
server's org.
The listing reads the namespace
registry, where a namespace's first write registers it, a write without a token included
on a single-user server. A namespace not listed (under a `*` claim, one whose rows were
written before a write registered it, or one written without a token on a server with
sign-in off and another identity provider, which registers none) exports with
`loom export --namespace NS --out DIR/NS`, which writes the folder the import of `DIR`
reads; a run without a token prints that line. A listing that says it left namespaces out
(a restricted namespace whose gate could not be read, a token's inherited namespaces) ends
the export with exit 1 before any folder is written. Only namespaces of kind `memory` are
exported; code-index, collection, tracker and benchmark namespaces are left out. The
export refuses a folder that holds a single namespace's export (a root `index.md`), the export of one namespace refuses a folder of
namespace folders, and the import refuses a folder that holds both, so start from an
empty directory. A private git repository can then hold the memory of every listed
namespace:

```bash
loom export --out ~/loom-memory
git -C ~/loom-memory add -A
git -C ~/loom-memory commit -m "Export memory" && git -C ~/loom-memory push
```

On a new machine, with Loom running (and signed in, if it asks for sign-in), clone the
repository and import it.
Each namespace folder lands in the namespace it is named for, and each row under the
agent, user and session it was exported with:

```bash
git clone <repository> ~/loom-memory
loom import ~/loom-memory
```

A namespace named outside the naming rule (lowercase letters, digits and hyphens), which
an older namespace, one written with auth off or a single sign-on account's whose email
has other letters can hold, is not exported with the others: the export names it and
exits 1, since some such names (`a/b`, `..`, `Team` beside `team`) are no folder the
import of `DIR` reads back. Export it with `--namespace` and
`--out` of a folder of its own, and import that folder with `--namespace`. A Loom that
stores nothing under such a name refuses it as a new namespace.

The rows are stored with an `okf:` source trace and `source_class: imported`, unless a
file declares `derived` or `external`, because the new machine's Loom did not see them
written. Raw chunks and session digests travel too. A raw chunk is stored under the agent
`okf-import` (or `--agent`) rather than its facts' writer, so search does not link a chunk
to its fact and deleting a restored fact leaves its chunks. A session digest is stored
under the agent its file names, or under `--agent` when the import names one: the
importing Loom stores a digest only where it finds the rows the digest repeats, and a
restore puts each row back under its writer's agent. The importing Loom embeds every
chunk, and every digest the import sends, again on every import, and stores again each
digest it accepts, as a new version with the time of the import: pass `--no-evidence` to
later imports to skip that cost. An import after a later pull writes the new and changed
rows, and nothing for a row that has not changed. It does not send the digest of a session
in which this machine has since written a row of its own. A
restored row is the bundle's copy (an `okf:` trace), so that import also puts its file
back over an edit made to it on this machine that keeps the trace ([Import](#import)).

Deletes reach the other machine only through `--prune`, which needs `--agent`: a machine
that follows another imports every run, its first included, with the same agent, such as
`loom import ~/loom-memory --agent from-laptop --prune`, and its copies are that agent's
rows. What arrives is the removal: the follower's copy is withdrawn and its text is not
refused there ([Import](#import)).
A link removed on the machine it follows leaves it the same way, on the next
pruning import. A first import without `--agent` and later ones with it leave two copies
of each row. Each export pushes only the memory one Loom holds. Two machines that each
run a Loom of their own and both write exchange their rows through a folder each, with
`loom export --own`
([two machines that both write](../../operations/okf-sync.md#two-machines-that-both-write));
machines that connect to one Loom server share its memory and need no exchange. Git
keeps every exported version, and an erasure in
Loom does not reach the repository's history. A row with `sensitivity` `high` stays home,
as in any export, unless `--include-high`. An export that did not read every row, because
the namespace changed while it read, leaves the files of rows that left, and an import
with `--prune` refuses that bundle until the next export. A namespace removed from Loom
keeps its folder until you delete it.

## CI gate

`integrations/okf-ci/okf-lint.yml` is a GitHub Actions workflow for the repository that
holds the bundle:

1. Copy it into that repository as `.github/workflows/okf-lint.yml`.
2. Set `LOOM_REF` to a 40-character Loom commit SHA of a release that has `loom lint`: the
   one this page comes from or a later one. The job refuses any other value (the file
   ships with it empty): the rules are versioned with Loom, and a branch or tag can move
   under a green check.
3. Set `OKF_ROOT` to the bundle directory, the one holding the root `index.md` (default
   `.`): one namespace's bundle, or a matrix over the namespaces the repository holds.

The job checks out Loom at `LOOM_REF` beside the bundle and runs the lint with
`uv run --frozen`, so the packages come from that commit's `uv.lock`: one `LOOM_REF` is
one set of rules and one set of dependencies. It runs the lint with `--json`, prints the
summary and the first forty findings (sorted by severity, id and path) into the job log,
uploads `okf-lint.json` as an artifact, and fails on exit 2 or on a lint that did not run
(any other exit code, or no report). Warnings pass, with the report kept for the reviewer.

Every action is pinned to a full commit SHA, with its version in a comment. The workflow
asks for `contents: read` only, and neither checkout keeps the token in the git config
(`persist-credentials: false`). The lint itself opens no network connection and needs no
ClickHouse. `integrations/okf-ci/README.md` describes each check.

### Run the gate locally

The same command gives the same result:

```bash
git clone https://github.com/ClickHouse/loom .okf-lint-loom
git -C .okf-lint-loom checkout <LOOM_REF>
uv run --project .okf-lint-loom --frozen --python 3.12 loom lint <OKF_ROOT>          # human report
uv run --project .okf-lint-loom --frozen --python 3.12 loom lint <OKF_ROOT> --json   # the CI report
```

## Limits

- **A bundle is a snapshot.** Changes made in Loom after the export are not in it until
  the next export; re-export before editing a stale bundle.
- **Removals travel only with `--prune`,** and only for rows and links the import wrote.
  A row the prune keeps (locked, another writer's, or changed during the run) keeps the
  links at it until a run prunes it.
- **A link can outlive a pruned row.** When a run prunes a row and does not retract a
  link at it, the link stays: on each later run its key is neither in the bundle nor
  pruned by that run, and the last line counts the link as kept. That happens when the
  pruning run passed `--no-links`, its bundle was not marked `loom.links_complete`, the
  server did not list the caller's own links, the read of them failed or was answered in
  part, the read left the link out because it names a row the token does not read, the
  retraction failed, or the run stopped between the row prune and the retraction. A link
  at a row deleted at the target by other means stays the same way.
  The count of kept links also holds every live link with a key outside this bundle that
  an import of another bundle wrote under the same subject, and no output names the kept
  links: `memory.export_evidence` with `kind: edges` and `own: true` lists the caller's
  links. Retract the ones that are left over with `memory.link` and `tombstone: true`,
  with a token of the import's subject.
- **A retraction is not conditional.** A link made by hand with a token of the import's
  subject, on an edge the run is retracting and after the run read its links, is
  retracted with it.
- **Two bundles imported with tokens of one subject share a link's row.** When both hold
  the two keys of a link, each run of a bundle that does not hold the link retracts it,
  and each run of a bundle that holds it writes it again. Import such bundles into
  namespaces of their own, pass `--no-links` to one of the imports, or, on a server
  that issues tokens, give each import a token with a subject of its own.
- **A merged concept reinforces its row once per agent.** The target records the merge's
  `evidence` event only while the agent the concept is written under has none on the row,
  so concepts imported under two agents (two `--agent` values, or no `--agent` and two
  writers at the source) reinforce one row twice. An `evidence` event one of that agent's
  other writes recorded on the row counts too; the merge then records none. Two writes
  that merge into the row within a second of each other can both record it, and with
  `LOOM_RETENTION_MEMORY_USAGE_EVENTS_DAYS` set a run records it again once the earlier
  event has left the [usage window](../memory/retention-and-erasure.md#the-usage-ledger).
- **High-sensitivity rows stay home** unless you pass `--include-high`: a row is high by
  its `sensitivity` field or its `sensitivity:high` tag. A row whose sensitivity the export
  could not read, or read as a level it does not know, stays home too. So do the raw chunks
  and session digests linked to such a row, and any whose text holds a high shape (a
  credential, card number, SSN or stated PIN; raw text has no sensitivity column, so the
  detector `memory.set` runs decides, whatever `LOOM_MEMORY_SENSITIVITY_AUTODETECT`
  says). The lint warns when a high row travelled.

## Related

- [Writing memory](../memory/writing.md) and
  [conflicts and refusal](../memory/conflicts-and-refusal.md): what an import goes through.
- [History and provenance](../memory/history-and-provenance.md).
- [Entity graph](../entity-graph.md): the typed edges `relates_to` carries.
