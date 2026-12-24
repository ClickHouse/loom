---
description: Export a signed zip of an org's audit rows, read receipts and erasure receipts for a window, and check it offline with no token or network.
seo:
  title: Signed evidence pack of the audit trail
---

# Evidence pack

An org admin, or a platform admin for any org, exports an evidence pack: a zip of what
their own reads of the audit trail return for a window, with a manifest that names each
file's SHA-256 and size and a signed note over the manifest. `loom compliance verify`
checks a pack offline: no login, no configuration, no network.

```bash
loom compliance export --from 2026-01-01 --to 2026-01-31
loom compliance verify evidence-acme-20260101-20260201.zip
```

A pack is never stored on the server. Loom keeps one row per export in
`loom.compliance_exports`: its id, the window, the sections, the bytes sent, the
manifest's SHA-256 and the signing key's id. A user erasure blanks the row's `actor`. A
downloaded pack is outside Loom: no erasure reaches it.

## What a pack holds

| File                  | Rows                                                                                                                                                        |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `audit.jsonl`         | the [audit log](./audit.md) rows `audit.list` answers the caller over the window, org-wide, newest first                                                    |
| `reads_summary.jsonl` | the [read receipts](./audit.md#read-receipts) `audit.reads` answers the caller, counted by day, namespace, operation, bot, leg and person, oldest first     |
| `reads.jsonl`         | with `read_rows` (`--read-rows`) only: those receipts one per line, in each receipt table's key order                                                       |
| `erasures.jsonl`      | each erasure `erasure.list` shows the caller, requested in the window, as `erasure.status` answers it, newest first                                         |
| `canaries.jsonl`      | each [security canary](../../architecture/security.md#security-canary) check of the rounds of `security_canary_org` in the window ([below](#canary-rows))   |
| `manifest.json`       | the format, org, window, role and its scope sentence, the integrity sentence, each file's `name`, `sha256` and `bytes`, the signing key and the key history |
| `manifest.sig`        | a signed note whose body is `loom-evidence-pack/1` and `sha256:<the manifest's SHA-256>`, signed by the audit key                                           |

`sections` selects among `audit`, `reads_summary`, `erasures` and `canaries` (default: all four);
the files keep the order above whatever order they were sent in. Each line is one row as
JSON with sorted keys, keeping only the fields its section lists: no stored row hash,
content hash or digest of an operation's input reaches a pack. An `audit.jsonl` row
carries `mirror`, `false` on each: an org-wide `audit.list` answers no purge in a
namespace's mirror. Every zip entry carries the same timestamp, so two exports of the
same rows differ only in the manifest's `created_at` and its signature.

### Canary rows

`canaries.jsonl` lists each check of the rounds that started in the window in the
deployment's `security_canary_org`, whatever org the pack is of, to a platform admin
alone: an org admin's pack holds none. The rows are read from the store of the server
that exports the pack. On a cell deployment they live only on the cell that takes
`security_canary_org`'s work, where the rounds run: a pack exported there holds the same
rows for every org and platform admin of a window, and a pack exported on another cell
holds none.

### What the caller's reads leave out

The pack holds what the exporting admin's own reads return, so its rows are those the
dashboard's Audit log shows them. The manifest states the limit in one fixed sentence per
role, the same bytes in every pack of that role:

- Org admin: "This pack holds what an org admin's own reads return for the window. Those
  reads leave out restricted namespaces without the admin's direct grant and literal
  claim, and collections the admin holds no grant on."
- Platform admin: "This pack holds what a platform admin's own reads return for the
  window. Those reads leave out restricted namespaces other than repositories without the
  admin's direct grant and literal claim, bot ceilings and bot keys' uses aside, which
  are listed to platform admins as the bot registry lists them."

### What the signature proves

`manifest.json` states it: "The manifest signature proves the files unaltered since
export. The integrity of the audit history before export is Loom's checkpoint chain,
checked by the operator's loom compliance verify-chain." The pack shows that its files
are those the server wrote; [`loom compliance verify-chain`](./audit.md#verifying-offline)
shows, with database access, that the stored rows were not edited before the export.

## Exporting

`compliance.export` answers the plan and writes nothing: the window as the pack covers
it (`until` clamped to now), each file's estimated size, the role and its sentence, the
active audit key and the stream route with the body to send it: the op's fields the
request sent, `until` clamped, so a pack streamed during a rolling upgrade by a server
of another build holds that build's default sections. `POST /v1/compliance/pack` with
that body streams the zip. The SDK's `agent.compliance.export(path, since=..., until=...)`
and `loom compliance export` do both (`export(path, plan=...)` takes a plan already
read), writing `<file>.partial`, created anew and readable by its owner alone, and
renaming it once the stream ended whole. `--check` prints the plan only.

`loom compliance export` takes dates: `--from 2026-01-01` starts at that day's 00:00Z and
`--to 2026-01-31` covers that whole day (the window ends at 2026-02-01T00:00:00Z); a
time is taken as given, UTC when it names no zone. `--org` defaults to the token's org,
`--out` to `evidence-<org>-<since>-<until>.zip`, and `--json` prints the plan with the
`path` and `bytes` written.

The plan and the stream refuse the same way:

- **One window at most `compliance_export_max_window_days` long** (default 366): a wider
  one answers 422 `window_too_wide` with `days` and `max_days`; an empty one,
  `window_invalid`.
- **One pack at most `compliance_export_max_bytes`** (default 2 GiB): the estimate is the
  rows each file's read counts times a fixed size per row (`audit` 235 bytes,
  `reads_summary` 160, `reads` 420, `erasures` 2,048, `canaries` 300), and a larger one answers 422
  `pack_too_large` with each file's estimate in `sections`. A pack that grows past the
  limit while it streams stops there.
- **One export per org at a time**: another answers 409 `export_running`.
- **Every section readable before the first byte**: each section's first page is read
  before the stream starts, so a section that cannot be read answers 503
  `evidence_unavailable` naming it, as does an audit key that does not open. The read
  summary is the exception: only its scope is checked before the stream, and each of its
  monthly statements starts as its file is written, so one that fails there leaves an
  incomplete pack rather than a 503.

Each export writes a `compliance.export` audit row when it starts and a
`compliance.exported` row naming the manifest's SHA-256 and the pack's size before
`manifest.json`, `manifest.sig` and the zip's central directory are sent. With a
[governance journal](../../architecture/governance-journal.md#evidence-records) store
configured, it hands the governance outbox a `compliance.export` record of the export id,
the window, the sections, the manifest's SHA-256 and the key id before that row. A pack
whose stream stopped before that row, for a failed read, the size limit, a lost lease, a
client that left (`client_gone`), the server stopping (`cancelled`), an error of the
stream's own (`stream_failed`), an outbox that refused the record (`evidence_unavailable`)
or an audit row that could not be written, holds no signature and never verifies, even
with its central directory rebuilt from the entries it holds; its export row is `failed`
and a `compliance.export_failed` audit row names the reason. The journal store itself may
be down: only the outbox must take the record. With a store configured, the manifest's
key history is the journal's (its genesis and rotation records), and only a key it lists
signs: the process serves the history it kept from the journal while the store does not
answer. A process that has read none, or whose history does not list the signing key yet,
refuses the export before it streams with 503 `evidence_unavailable`, its message naming
the journal's key history. A key rotated while the pack streams, which the history does
not list yet, stops it before its manifest with the same reason. Retry once the store
answers or the drainer has recorded the key's rotation
([audit](./audit.md#checkpoints-in-the-governance-journal)). A pack that stops after its
record, such as one whose `compliance.exported` row was refused, keeps the record: it
names the manifest whether or not the pack completed, and the export row, `done` or
`failed`, says which. An export refused once its row is written ends the same way: its
`compliance.export` audit row could not be written, its lease was lost, the steps before
the stream ran out of time (`prepare_timeout`), or the server stopped during them
(`cancelled`). The export lease is given back before a whole pack's response ends, so the
org's next export can start at once.

## Verifying

```bash
loom compliance verify evidence-acme-20260101-20260201.zip
loom compliance verify evidence-acme-20260101-20260201.zip --trusted-key 'loom.audit+1a2b3c4d+AQ...'
```

`verify` reads the signature against the pack's own key history, checks the manifest's
SHA-256 against the signed note, then each listed file's SHA-256 and size, read a chunk at
a time, and refuses a file the manifest does not list or a name the zip holds twice. It
needs the `cryptography` package (`pip install 'clickhouse-loom[compliance]'`).

| Exit | Meaning                                                                                                                                                                             |
| ---- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 0    | verified                                                                                                                                                                            |
| 1    | a file or the manifest was changed, a file is missing, unlisted or in the zip twice, or the signature is by no key of the history or pinned                                         |
| 2    | incomplete or unreadable: no central directory (an export cut short), no manifest or signature, a file encrypted or compressed by a method the verifier lacks, or no `cryptography` |

A pack signed before a key rotation verifies after it: the manifest carries every key's
public half. The key history travels with the pack, so whoever rewrites the history and
signs again makes a pack that checks against itself. Pin the deployment's keys with
`--trusted-key` (repeatable) to refuse any other. A verifier key is a `vkey` of the
`key_history` in `manifest.json`: read them from a pack you exported yourself from the
deployment, and pin those when you check a pack someone hands you. Each key's history
entry stays in every later pack, so a key pinned once still verifies the packs it signed
([audit key](../../architecture/security.md#audit-key)).

## Metrics

`loom.compliance.exports` counts packs sent whole (`result` `ok`), and exports and plans
refused with a 4xx (`refused`) or failed with a 5xx or a stream that stopped short
(`failed`): a plan answered is not counted. `loom.compliance.export_bytes` and
`loom.compliance.export_duration` record each pack's size and time
([telemetry](./telemetry.md)).

## Where to use it

- `compliance.export` ([reference](../../reference/operations/compliance.md#complianceexport)):
  in the dashboard, Audit log → Evidence pack; `loom compliance export`, and
  `loom compliance verify` offline; `loom call compliance.export` answers the plan. Not
  served over MCP: an admin exports the pack outside the chat.

## Related

- [Audit log](./audit.md): the rows, the checkpoint chain and `verify-chain`.
- [Retention and erasure](../memory/retention-and-erasure.md).
- [Security architecture](../../architecture/security.md).
