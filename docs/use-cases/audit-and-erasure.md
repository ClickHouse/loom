---
title: "How do I prove what an AI agent knew, and that a user's data was erased?"
description: "Read the audit log, read receipts and past-time answers for what an agent was served, and the erasure receipt for a user or namespace that was erased."
seo:
  title: "How do I prove what an AI agent knew, and that a user's data was erased?"
---

# How do I prove what an AI agent knew, and that a user's data was erased?

## Short answer

"Auditing what the agent knew and when" is the audit log, the read receipts, and a past-time read of what a request would have returned. "How do you evidence data erasure?" is `erasure.request` for a user or a namespace, then the receipt on `erasure.status`, which a signed evidence pack can carry out of the server. These are engineering records. They are not a compliance certification.

## The audit log and its checkpoints

Audit rows, the `audit_verifier` worker and the checkpoint chain are on by default. ClickHouse Loom writes a row to `loom.audit_log` for each operation that changes state in a way someone may have to account for. Each row carries a SHA-256 of its own content. A worker seals closed hourly windows into a hash chain: the row count, a SHA-256 over the sorted row hashes, and a `checkpoint_hash` that includes the previous checkpoint. A per-row hash catches a modified row. The checkpoint chain covers a deleted one. [Audit log](../features/observability/audit.md).

A ClickHouse administrator can still edit the table. The verifier shows an edit or a deletion it rechecks. An edit made after a closed window was hashed, and not queued again, is not re-examined by the worker. `loom compliance verify-chain` over the older windows is the check for that edit. Deleting the newest checkpoints, with their windows' rows, leaves a shorter chain that still verifies. That deletion is detectable only against an earlier report of the same command. [Limits](../features/observability/audit.md#limits-and-failure-modes).

The transport's audit writes are fail-open: a failed insert loses the row. Under the Postgres authority, a memory revision's audit row is stored with the revision and is not fail-open. [Limits](../features/observability/audit.md#limits-and-failure-modes).

Audit rows expire only when a retention window is set. There is no TTL on the audit log by default. [Retention](../features/memory/retention-and-erasure.md).

## What an agent was served

`audit.reads` lists read receipts for namespaces the caller administers: which item a request read, in which namespace, by which reader, for which person, and through which leg. It reads the receipt tables, not `loom.audit_log`. A receipt holds identifiers and a hash. It never holds content, a prompt, query text or a live call's parameters. It records that the server built the answer, not that the client received it. [Read receipts](../features/observability/audit.md#read-receipts) · [What a receipt holds](../architecture/read-receipts.md).

A past-time read answers what was in force at an earlier instant. `known_as_of` is record time: what a read at that instant would have returned. `as_of` is world time: what memory says held on that date. Send both to ask what ClickHouse Loom held at `known_as_of` about the date `as_of`. A read of the past writes no memory. [Past-time reads](../features/memory/past-time-reads.md).

`run.reliance` with `include_content` returns, for each revision a run was served, the text the history holds of it beside what the item says today. `complete` is true only when no gap is listed. Gaps include a receipt from before the retained history, an item that was reported and never read, and a key past its retention window. An erased key answers as one the history never held. [What a run was served](../features/memory/past-time-reads.md#what-a-run-was-served).

Conversations, code and tracker records are not read at a past time. The coverage block says `none` for those kinds.

## Erase a user or a namespace, then read the receipt

`erasure.request` erases one scope everywhere ClickHouse Loom keeps it, and returns once it can show nothing in scope is left. An org admin requests `user_id` to delete the rows filed under that user id in every namespace of the org. An admin of a namespace, or an org admin, requests `namespace` for one namespace. The request deletes the rows it reaches. It does not tombstone them. `memory.clear` tombstones one agent's or user's memories in one namespace only, and is not this erasure. [Retention and erasure](../features/memory/retention-and-erasure.md#erasure).

The last step counts residue. Any row it counts fails the run. `erasure.status`, and the answer of `erasure.request`, carries the receipt of the latest run's census: every store it counted and the count, zeros included. `census` is null when the latest row holds no census that counted every store. [The receipt](../features/memory/retention-and-erasure.md#the-receipt).

A `user_id` erasure does not remove every row a person wrote while signed in as themselves. Those rows are filed under another user id, usually `-`, with that person as `actor`. The erasure page lists what a user erasure leaves, including some receipts kept until receipt retention drops them.

Over MCP, `erasure.request` serves the `session` scope only.

## A signed pack, checked offline

An org admin exports an evidence pack: a zip of what their own reads of the audit trail return for a window, and of who holds access at the export, with a manifest of each file's SHA-256 and size and a signed note over the manifest. `loom compliance verify` checks a pack offline: no login, no token, no configuration and no network. The pack proves its files are unaltered since the export. `loom compliance verify-chain` is the check that the stored rows were not edited before the export. A pack is never stored on the server. A downloaded pack is outside ClickHouse Loom: no erasure reaches it. [Evidence pack](../features/observability/evidence-pack.md).

## When another tool fits better

These records show what the server stored, what a read returned, and what an erasure's census counted. They do not show what a model did with the text after it left the server, and they do not show a prompt that was never sent to ClickHouse Loom.

A ClickHouse administrator who can edit `loom.audit_log` can change a row. The verifier shows the edits and deletions it rechecks. It does not stop the edit, and it does not re-examine a closed window that was already hashed unless that window is queued again. Deleting the newest checkpoints needs an earlier `loom compliance verify-chain` report before the deletion. A database only the people who audit can administer is the boundary. ClickHouse Loom does not add a second one inside ClickHouse.
