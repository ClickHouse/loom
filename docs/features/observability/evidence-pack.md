---
description: Export a signed zip of an org's audit rows, read receipts, erasure receipts, grants, bots, credentials, sources and residency, and check it offline with no token or network.
seo:
  title: Signed evidence pack of the audit trail
---

# Evidence pack

An org admin exports an evidence pack of their org: a zip of what their own reads of the
audit trail return for a window, and of who holds access and credentials and where the
data is kept at the export, with a manifest that names each file's SHA-256 and size and a
signed note over the manifest. `loom compliance verify` checks a pack offline: no login, no
configuration, no network.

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
| `grants.jsonl`        | the grants `grants.list` answers the caller on each namespace in scope, with the person's last activity ([below](#access-and-residency-rows))               |
| `bots.jsonl`          | the org's bots as `/v1/admin/bots.list` lists them to the caller, then the consents `delegation.list` shows it                                              |
| `credentials.jsonl`   | each credential `credentials.list` lists the caller in the org, with its age and uses, never its value                                                      |
| `governance.jsonl`    | the sources, live sources, tracker sources and legal holds of each namespace in scope, each source with its upstream host                                   |
| `residency.jsonl`     | the deployment's residency statement, then the stores, endpoints and trace destinations its settings name, the same in every pack                           |
| `manifest.json`       | the format, org, window, role and its scope sentence, the integrity sentence, each file's `name`, `sha256` and `bytes`, the signing key and the key history |
| `manifest.sig`        | a signed note whose body is `loom-evidence-pack/1` and `sha256:<the manifest's SHA-256>`, signed by the audit key                                           |

`sections` selects among `audit`, `reads_summary`, `erasures`, `grants`, `bots`,
`credentials`, `governance` and `residency` (default: all of them);
the files keep the order above whatever order they were sent in. Each line is one row as
JSON with sorted keys, keeping only the fields its section lists: no stored row hash,
content hash or digest of an operation's input reaches a pack. An `audit.jsonl` row
carries `mirror`, `false` on each: an org-wide `audit.list` answers no purge in a
namespace's mirror. A restricted namespace that `audit.jsonl` rows name, such as a copy's
source or a moved document's other end, leaves one `namespace.restricted_access` audit row
a pack, written before the first rows that name it stream, however the rows the caller is
served fall into the section's reads. Every zip entry carries the same timestamp, so two exports of the
same rows differ only in the manifest's `created_at` and its signature.

### Access and residency rows

`grants`, `bots`, `credentials` and `governance` hold what their listings answer the
caller when the pack is exported, whatever the window. Each per-namespace read is made on
the namespaces the caller's org-wide reads admit, as `audit.list` admits them, read once a
pack, in name order, a few namespaces at once, through the read's own role check: a
namespace it refuses adds no row and no mark, and no file counts what a read leaves out.
A read the check refuses because a grant, an account or a classification it needed could
not be read stops the pack with 503, as any failed read does; so does a listing that
leaves a row out for that reason, and a list of namespaces in scope that does, whether it
hides the one namespace whose grant was not read or, with the restricted set or the
repository registry unread, every namespace. The `last_active` of `grants` comes from the
audit rows the caller is served, read as `admin.users` reads them, in the namespaces an
`audit.list` by the caller that names no namespace reads: for a caller that reads the org
whole, outside the namespaces a listing of the org leaves out for it, the repositories its
reach as an org admin does not cover, the namespaces its claim names that the gate refuses
it and the collections it cannot read, and without an erasure row under `-` that names
one; for any other, the namespaces it reads. It leaves out a row of one document's
removal, deferral, purge, rewrite or held erasure in a namespace the caller's label scope
leaves a row of out, which carries no label. Where `admin.users` would withhold it (a
label state that cannot be read, or the org's audit rows in the namespaces it reads carry
more than 50,000 label lists and namespaces of rows of one document, served or not), each
row's `last_active` is null with `last_active_withheld` true beside it, so no null reads
as no activity; a row whose last activity was judged carries no such field
([counts of audit rows](../../architecture/labels.md#audit-rows-of-labelled-rows)). A
grant, a restricted set or a repository registry that cannot be read when the last
activity is read stops the pack with 503, as it does when the list of namespaces in scope
is read, and so does a label state that cannot be read for any caller but an org admin's
own token under no narrowed audience, as `admin.users` answers that caller 503 then. Each
read of a restricted namespace leaves the `namespace.restricted_access` audit row its op
leaves when called directly, with `transport` `compliance.pack`.

| File          | Read, as the caller                                                                                                                                                                                                          | Fields kept                                                                                                                                                                                                                                                                                                                                                                                        |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `grants`      | `grants.list` per namespace, each person's `last_active` the latest `admin.users` lists for the row's subject and its other spellings (`also`), from the audit rows the caller is served, read for the whole org once a pack | `namespace`, `subject`, `also`, `role`, `status`, `pending_role`, `granted_at`, `granted_by`, `last_active`, `last_active_withheld`                                                                                                                                                                                                                                                                |
| `bots`        | `/v1/admin/bots.list` for the org, then `delegation.list` with scope `org`                                                                                                                                                   | bots: `name`, `active`, `namespace_roles`, `key`, `issuer`, `max_token_s`, `max_agents`, `max_access_token_s`, `platform_admin`, `flags`; consents: `consent_id`, `bot`, `person`, `kind`, `namespaces`, `audiences`, `granted_at`, `expires_at`                                                                                                                                                   |
| `credentials` | `credentials.list` with scope `org`                                                                                                                                                                                          | `credential_id`, `kind`, `org`, `owner_scope`, `namespace`, `holder`, `owner`, `held_by`, `reference` (no profile digest), `feed`, `scope`, `verified_at`, `sealed_at`, `age_days`, `overdue`, `root`, `uses`, `uses_total`                                                                                                                                                                        |
| `governance`  | `knowledge.source.list`, `live.source.list` and `knowledge.legal_hold.list` (released holds too) per namespace, and `tracker.source.list`                                                                                    | sources: `namespace`, `name`, `kind`, `upstream_host`, `held_by`, `reader`, `credential_mode`, `access`, the retention fields, `on_hold`, `hold_ids`, `rule_counts`, `excluded_items`, `tier`, `tier_check`, `pending_changes`, `rules` (as the listing shows them), `counts_withheld`; live sources add `engine`; holds: `hold_id`, `namespace`, `state`, `placed_by`, `placed_at`, `released_at` |
| `residency`   | settings only                                                                                                                                                                                                                | a `statement` row, then one row per place: `kind` (`provider`, `store` or `telemetry`), `setting`, and `host` or `region`                                                                                                                                                                                                                                                                          |

A bot's audience, claims and key set URL, a rule's value and note, a hold's reason and a
person's contact email are left out: no evidence question needs them. A source's
`counts_withheld` is true where the listing did not count its documents for the exporting
admin, whose labels may hide one: its 0 and `{}` counts are then not counts. A source's
upstream host is its kind's API host; a source a worker holds names none (`held_by:
source_worker`), since the worker holds its endpoint; a live source names its host only
to namespace admins, as `live.source.list` shows it, and the field is absent otherwise; a
tracker source is listed under the first of its namespaces in scope. A code repository's
remote is shown by no read, so none is listed. Only the caller's own org's listings are
read, so no other org's upstream appears in any file.

`residency` reads no org's rows. Its first row is `deployment_residency_statement`. The
rows after it are sorted by `kind`, `setting` and host or region: the `provider` rows,
then the `store` rows, then the `telemetry` rows. Each names in `setting` what places the
data: a setting, or the environment variable or dashboard page that does. These are the
places it names:

- stores: ClickHouse's `ch_host` and, while it is set, `ch_analyst_host`, the second
  compute that runs analyst statements on the same data (neither with `storage=chdb`,
  which runs in the Loom process), `pg_dsn`'s first `host`, else its `hostaddr` (none for a Unix
  socket; a service file and `PGHOST` are not read), and, while `document_s3_bucket` is
  set, `document_s3_endpoint_url`'s host or, with AWS S3 (no endpoint),
  `document_s3_region`;
- providers: `document_extractor_url` and each `document_extractors_json` entry; every
  model endpoint that carries tenant content, as the inference gateway check reads them:
  `openai_base_url` and `anthropic_base_url` while their provider's key is set or a
  workload token stands in for keys (a job's model may name either provider, and one with
  neither runs on the fake client), `embedding_base_url` while `embedding_provider` is
  `compatible`, the one embedder that sends there, the local LLM root while the LLM or the
  assistant uses it (named `Models & keys` when it was set there) and each
  `rerank_endpoints_json` entry; `bedrock_region` while Bedrock serves the LLM, the
  assistant or the embedder or the region is set, `vertex_location` while it is set,
  Gemini's API host while Gemini embeds (named by `embedding_provider`, or by
  `embedding_model` where the model implies it), and Cohere's rerank API host while
  `COHERE_API_KEY` is set and no gateway is required, since a namespace may then pick
  `builtin:cohere`;
- telemetry, where spans go, which name the org, namespace and user and carry prompt and
  completion text where capture is consented: `otel_exporter_otlp_endpoint` while OTel is
  on and exports over OTLP (with `otel_exporter=ch` spans are written to the ClickHouse
  above), and `langfuse_url` while it and `langfuse_admin_token` are set.

A host row names a host only, never a user, password, port, path or query. An empty
region is the one the provider SDK's own configuration chooses.

### What the caller's reads leave out

The pack holds what the exporting admin's own reads return, so its rows are those the
dashboard's Audit log shows them. The manifest names the role, `org_admin`, and states the
limit in one fixed sentence, the same bytes in every pack: "This pack holds what an org
admin's own reads return for the window. Those reads leave out restricted namespaces
without the admin's direct grant and literal claim, and collections the admin holds no
grant on."

The audit file's label filter loads the items of the label sets of the derived shadow of
each target whose labelled rows the file's rows name, within the bounds a page of
`audit.list` has
([audit rows of labelled rows](../../architecture/labels.md#audit-rows-of-labelled-rows)),
but its pages cannot end early: once the export has loaded 40,000 item rows for those
shadows' label sets, the rest load within its own bounds, and a row whose label set no
longer fits there is left out of the file.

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
`path` and `bytes` written. A plan whose `ignored_args` names `--sections` or
`--read-rows` (`sections`, `read_rows`), from a server that does not know the field, is
not the pack asked for: the command prints `not applied by this server: <field>; try
again after the upgrade` on standard error, streams nothing and exits 1.

The plan and the stream refuse the same way:

- **One window at most `compliance_export_max_window_days` long** (default 366): a wider
  one answers 422 `window_too_wide` with `days` and `max_days`; an empty one,
  `window_invalid`.
- **One pack at most `compliance_export_max_bytes`** (default 2 GiB): the estimate is the
  rows each file's read counts times a fixed size per row (`audit` 235 bytes,
  `reads_summary` 160, `reads` 420, `erasures` 2,048, `grants` 200, `bots` 300,
  `credentials` 400, `governance` 1,024; `residency` is 8,192 for the whole file). The access files are counted from one page each: `grants` is
  `admin.users`' count of users times the grants per user on its first page, `bots` the
  org's bots, `credentials` its first page, and `governance` one row a namespace in scope.
  The `audit` count takes only the rows whose subject carries no labels (`row_labels`),
  which every reader of their namespace is served, and names no `review_rule`, which a
  per-item decision's review row names and which, with no item entry, no reader is
  served. Each adds to the 235 bytes the mean
  length of the subjects among them that every reader is served as stored. The rows whose
  subject a reader can be served cut, such as an erasure's, which carries its counts, or a
  copy's, which names its source, count at that mean and add none of their stored length.
  The estimate thus depends on no row and no part of a subject a caller can be refused,
  so a caller who reads labelled rows, or cut subjects longer than the mean, gets a file
  larger than its estimate. A larger pack
  answers 422 `pack_too_large` with each file's estimate in `sections`. A pack that grows
  past the limit while it streams stops there, the audit file's labelled rows included.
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
