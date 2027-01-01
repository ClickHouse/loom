---
description: Follow a memory from the write that saves it, through a code change and a review, to expiry, deletion and erasure.
seo:
  title: Memory lifecycle from save to erasure
---

# Memory lifecycle: saved, stale, reviewed and forgotten

A code change flags a memory, or hides it from search, and does not delete it. A memory has no default lifetime. This page follows one memory from the write that saves it, through a code change and a review, to expiry, deletion and erasure.

| Stage  | What Loom does                                                                                                   | The row                                                  |
| ------ | ---------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------- |
| Saved  | `memory.set` stores it `active`.                                                                                 | Served.                                                  |
| Code   | The link worker sets `code_state` after an indexed commit.                                                       | Still stored. A memory with no code link is not flagged. |
| Search | Returns `code_state`, ranks a memory lower when its code changed, or leaves it out when every link is `missing`. | `memory.get` still returns it.                           |
| Review | Verify, correct, replace, reject or delete.                                                                      | Earlier text stays in `memory.history`.                  |
| End    | `valid_to`, `expires_at`, a configured window, prune, or an erasure.                                             | No timer unless a writer or an owner set one.            |

## Saved and fresh

A saved memory is `active`, and a default read serves it ([status](../../concepts/memory.md#status)).

A memory tagged `repo:<id>`, or written in the repository's code namespace, is linked to the definitions and files it names. The `memory_code_links` worker makes those links. It is on by default (`LOOM_MEMORY_CODE_LINKS_ENABLED`). How a name becomes a link is in [memories linked to code](../../concepts/memory.md#memories-linked-to-code).

A memory with no code link is not flagged when code changes. A fact that names no indexed definition is not rechecked when the repository changes.

## When code or related information changes

After a commit on the indexed trunk is fetched and indexed, the worker compares each link's fingerprint with the definition at that commit. The fingerprint is the definition's tokens, so whitespace, comments and most formatter changes stay `fresh`. An uncommitted or unpushed edit is not on that commit, so it changes no link. A [`code.refresh`](../code-index/freshness.md#pushing-freshness-from-ci) call follows the same commit once its ingest pass ends. [What happens when linked code changes](../../use-cases/memory-linked-to-code.md#what-happens-when-linked-code-changes).

| `code_state` | Meaning                                                                                                |
| ------------ | ------------------------------------------------------------------------------------------------------ |
| `fresh`      | The definition is where it was, with the text the memory was written against.                          |
| `moved`      | The file moved, or the definition was renamed and nothing else changed. A read names the new place.    |
| `changed`    | The text changed after the memory was written. `changed_since` names the commit on the indexed branch. |
| `unresolved` | The name is gone and a new definition may be it, but none certainly is.                                |
| `missing`    | The code is gone and nothing new took its place. The link is kept, so a revert can find it again.      |

The full rules for a rename, a file link and a called function are in [memories linked to code](../../concepts/memory.md#memories-linked-to-code).

A memory that calls a pull request or issue unfinished is labelled out of date once that item merges or closes after the text was written. [Memories a PR or issue made out of date](../../concepts/memory.md#memories-a-pr-or-issue-made-out-of-date).

A memory that rests on another, through `depends_on` or `derived_from`, carries an upstream note when that other memory changes after the resting memory was written or last confirmed. [When what a fact rests on changes](../../concepts/memory.md#when-what-a-fact-rests-on-changes).

## What the agent sees

A read that serves the memory returns `code_state`. For `changed`, `unresolved` or `missing`, `use_guidance.next_step` is `recheck_source`, and `changed_since` names the commit when one is known. The request does not fail. The warning does not stop an agent from using the memory.

Search ranks a `changed`, `unresolved` or `missing` memory below the next three results on the first page (`LOOM_MEMORY_SEARCH_CODE_CHANGED_PLACES`). A `moved` memory keeps its rank, and so does one a person pinned, locked or verified, and a hit placed by name. [Memory search](../../reference/configuration.md#memorysearch).

The namespace's `code_change_policy` decides what a read does. `retire_removed` is the default.

| Policy           | Search                                                                                                                                                                |
| ---------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `retire_removed` | Leaves out a memory whose links are all `missing`, and flags changed code. The memory returns to search when the code returns.                                        |
| `flag`           | Flags only. Every such memory stays in search.                                                                                                                        |
| `revise`         | As `retire_removed`, and asks a model whether a changed claim still holds. One that holds is re-anchored. A contradicted one gets a suggested correction on its link. |
| `retire_stale`   | Leaves out a memory with any `changed`, `unresolved` or `missing` link, in `memory.for_file` and `context.pack` too, and counts it in `stale_dropped`.                |

Under the first three policies, search leaves a memory out only when every link is `missing`, the caps cut no mention or link, the policy is `retire_removed` or `revise`, and the memory is not pinned, locked or verified by a person. Leaving it out of search is not deletion: `memory.get` still returns the memory, with its links. A pinned, locked or person-verified memory is only flagged, under `retire_stale` too. Any other memory `retire_stale` leaves out is back after `memory.verify`, until its code changes again. To leave stale memories out of one request under any policy, send `exclude_stale: true` to `memory.search`, `memory.for_file` or `context.pack`. With `LOOM_MEMORY_CODE_LINKS_ENABLED` off, links are not rechecked and search no longer hides a memory for its code. [Code-linked memories](../../reference/configuration.md#code-linked-memories).

No `code_change_policy` rewrites the memory. A separate link pass can swap an old name or path for the new one, and only in the repository's code namespace, when the swap is certain, nobody holds the memory (pinned, locked, verified or attested), the memory is `active` and not `high` or `conflicted`, the repository is indexed on one branch, and model calls are on. A namespace review rule can refuse that write. Every other memory keeps its text. `namespace.validate` lists the edits it did not apply as `code_rename_edits`. [A memory's text after a rename](../../concepts/memory.md#a-memorys-text-after-a-rename).

## Review, update or retire

[`namespace.validate`](../../reference/operations/namespace.md#namespacevalidate) (`code_links_stale`) lists the memories whose code changed, and the dashboard badges a card **Code changed**, **Possibly renamed** or **Code removed**. [Memories whose code changed](../dashboard.md#memories-whose-code-changed).

| The memory                | What to call                                                                                                                                                                                                                                                                                         |
| ------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Still true                | `memory.verify`. Clears the marks until the code changes again. [Still true](./history-and-provenance.md#still-true).                                                                                                                                                                                |
| Needs a correction        | `memory.update` or `memory.update_by_id`.                                                                                                                                                                                                                                                            |
| Replaced by another claim | A superseding write. The old row becomes `superseded` and `superseded_by` names the successor: a refinement under `newest_wins`, a `conflicts.resolve` decision of `revise`, or an update the conflict resolver is sure of. [How a write is judged](../../concepts/memory.md#how-a-write-is-judged). |
| Wrong                     | `memory.reject`. The row is not served, and extraction does not store that text again.                                                                                                                                                                                                               |
| Remove                    | `memory.delete`. A tombstone. Reads stop serving it. The bytes and earlier versions stay, and the removed value is refused.                                                                                                                                                                          |

A later change flags a verified memory again, and the new mark names the later commit. Every change, a tombstone included, is a new version. `memory.history` keeps them. [Versions and history](../../concepts/memory.md#versions-and-history).

## Expiry and forgetting

No memory table has a default TTL, and no sweep retires rows by age. [Retention](../../concepts/memory.md#retention).

`valid_to` is when the fact stopped being true. Search drops a row past it. `memory.get` still returns it. [Short-lived facts](./writing.md#short-lived-facts).

`expires_at` is when the row leaves reads, if a writer set `ttl_seconds` or an owner set a retention. Once it passes, `memory.get` answers `found: false`. The `memory_expiry_sweep` worker then applies `on_expire`:

| `on_expire`           | Effect                                                                                                                                                                         |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `tombstone` (default) | Tombstoned, with the 14-day restore window.                                                                                                                                    |
| `demote`              | Expiry cleared. Confidence is scaled down.                                                                                                                                     |
| `anonymize`           | The value is replaced by a marker; the row's evidence, rejection reason, entities, concepts and set-aside note are cleared and its embeddings retired. The row stays as proof. |

[Writer-set expiry](./retention-and-erasure.md#writer-set-expiry).

Configured retention is off until an owner or operator sets a window (`retention_days`, `LOOM_RETENTION_MEMORY_DAYS` and the other windows in [configured retention](./retention-and-erasure.md#configured-retention)). A window covers a key's version history with the key.

`loom memory prune` lists memories to consider removing and changes nothing until `--apply`, which expires the printed rows of one group. [Prune what is never read](./retention-and-erasure.md#prune-what-is-never-read).

`clean_up_auto` is off until a namespace admin turns it on. `misleading` expires memories agents reported as misleading. `misleading_and_unused` also expires unused ones, within a daily budget, and only rows a machine captured. [Automatic clean-up](./retention-and-erasure.md#automatic-clean-up).

Hiding, deleting and erasing are different:

| Ending                                      | Search                    | `memory.get`     | Bytes                                                   |
| ------------------------------------------- | ------------------------- | ---------------- | ------------------------------------------------------- |
| Code changed or removed, or past `valid_to` | Left out, or ranked lower | Still returns it | Kept                                                    |
| `memory.delete`, or `on_expire: tombstone`  | Not served                | Not served       | Kept, with history, until erasure or a retention window |
| `erasure.request`                           | Gone                      | Gone             | Removed everywhere Loom keeps that scope                |

[Delete is not erase](./retention-and-erasure.md#delete-is-not-erase).

## One lesson, from an edit to a deletion

A lesson is saved with `memory.set` in the repository's code namespace. Its text names `retry_fetch` in backticks and says that function retries a 429 at most three times. The name is one definition, so the link reads `fresh` and search serves the lesson.

Someone edits `retry_fetch` and pushes that commit to the indexed trunk. After the index and the link worker process it, a read carries `code_state: changed` and `changed_since` names the commit. `use_guidance.next_step` is `recheck_source`. Search still returns the lesson, below the next three results. The row is not deleted.

A reviewer reads the function. The limit is still three, so they call `memory.verify`. The marks clear, and the lesson ranks as `fresh` until the code changes again.

The function is replaced by `send_with_backoff`. A later write supersedes the old row when the namespace treats the new claim as a replacement: the old status is `superseded` and `superseded_by` names the new row, as a refinement under `newest_wins` or a `conflicts.resolve` decision of `revise` does. `memory.history` on the old key still has the first text.

The old text should not be saved again, so `memory.delete` tombstones the key and refuses that value. Search and `memory.get` stop serving it. The versions remain until an erasure or a configured retention window removes them.

## Related

- [Memory linked to code](../../use-cases/memory-linked-to-code.md): what a coding agent sees, and where to start.
- [History and provenance](./history-and-provenance.md): `memory.verify`, `memory.history`.
- [Retention and erasure](./retention-and-erasure.md): expiry, prune, erasure.
- [Writing memory](./writing.md): the operations.
