# Bring a document corpus from another search system

A team that answers questions from a search service over its documents can move that
corpus into Loom one source at a time. This guide says which piece of Loom serves each
kind of source, what to store with every document so callers keep what they had, how to
search the corpus the way the other system was searched, how to keep it clean, and how
to check the result before cut-over.

The examples read the server and the token from `LOOM_BASE_URL` and `LOOM_API_KEY`
([tokens and grants](tokens-and-grants.md)), and name the org `acme` and the shared
namespace `team-docs`. Each task is shown as its operation, its `loom` command or
`loom call`, and its dashboard control where one exists.

## Choose the path for each source

| The source                                                                                                   | Path                                                                       | What keeps it current                                               |
| ------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------- | ------------------------------------------------------------------- |
| A table or a view the team already fills                                                                     | A `table` source of the document worker                                    | The worker's turns, and a sync request after each run that fills it |
| A public documentation site                                                                                  | A `sitemap` source of the document worker                                  | A full listing a day, and a sync request from the deploy job        |
| Issues on a code host                                                                                        | The tracker feed's `documents` view, read by a `table` source              | `loom tracker-feed sync`, then a sync request                       |
| Markdown files in a repository                                                                               | `code.repo.set_documents`                                                  | The code ingest pass                                                |
| Named public channels of a chat workspace                                                                    | A [chat source](slack-channels.md)                                         | The source sync worker                                              |
| A shared folder of files, pages of a page store, a project tracker's documents, a meeting store's recordings | A [document source](../features/knowledge.md#document-sources) of its kind | The source sync worker                                              |
| A crawler or service of your own that keeps a source current                                                 | A source assigned to the service's account, synced by worker turns         | The service's own turns                                             |
| History that will not change, and a one-time load                                                            | `knowledge.bulk_add` with `replace`                                        | Nothing: it is loaded once                                          |

**A table or a site.** The document worker runs as a service with a service account's
token ([a document worker as a service](document-worker-as-a-service.md)). Write one
profile for each reader, a `table` profile for
[a table of documents](document-worker-as-a-service.md#a-table-of-documents-in-a-teams-own-clickhouse)
and a `sitemap` profile for
[a public documentation site](document-worker-as-a-service.md#a-public-documentation-site-from-its-sitemap),
then print each profile's digest:

```bash
LOOM_SOURCE_SYNC_CONFIG=/etc/loom-source-sync/settings/config.json loom-source-sync --check
```

```text
8492b82ab952fc18788d64e7a2ae4fa97e48e1abf8bb3081f25e48e254a4e89e  issues-table.json
e7b7bd09e0de9b07774eff0dfb663b99c3ab61bdf91d5d5a10f2ea4a1bec0578  product-docs.json
```

A namespace administrator assigns each source to the service account's subject with
`knowledge.source.worker_assign`, the digest naming the profile it approves:

```bash
loom knowledge source assign --org acme --namespace team-docs --name widgets-issues \
  --worker-subject sa:docs-sync --reader table --ref feed --generation 1 \
  --profile-digest 8492b82ab952fc18788d64e7a2ae4fa97e48e1abf8bb3081f25e48e254a4e89e \
  --selection listed --item acme/widgets --changed-since
loom knowledge source assign --org acme --namespace team-docs --name product-docs \
  --worker-subject sa:docs-sync --reader sitemap --ref docs --generation 1 \
  --profile-digest e7b7bd09e0de9b07774eff0dfb663b99c3ab61bdf91d5d5a10f2ea4a1bec0578 \
  --selection listed --item https://docs.example.com
```

```json
{
  "changed": true,
  "created": true,
  "name": "widgets-issues",
  "source_id": "7b0f9eb1-8ac4-4bd3-80fa-303fbc1cf49d"
}
```

On the dashboard, the Documents page's **Sources** → **Add a source** takes the same
assignment for a worker subject's connection. A table of exported chat threads, an export
of another store or a feed of the team's own is a `table` source like any other: one row
is one document.

**Issues on a code host.** The tracker feed keeps one row for each issue, whole, in its
[`documents` view](../features/tracker/github-feed.md#issue-documents): the body, every
comment, the labels and the state as tags. A `table` source reads that view, as the
first assignment above does. Run the feed, then ask for a sync:

```bash
loom tracker-feed sync --org acme --source widgets --repo acme/widgets \
  --writer-user feed_writer
loom knowledge source sync-now --org acme --namespace team-docs --name widgets-issues
```

**Markdown in a repository.** `code.repo.set_documents` keeps one document for each
selected file of an indexed repository, with its link and the date of the commit that
last changed it
([Markdown files as documents](../features/code-index/repositories.md#markdown-files-as-documents)).
From a terminal, `loom docs enable --repo <remote>` turns it on for an admin of the
repository. On the dashboard, **Repositories** → a repository → **Markdown files as
documents** holds the switch, the paths and the link template. The operation takes the
globs on the repository's trunk code namespace, and its `link_template` gives each
document its link to the code host or the documentation site. Every call stores
`link_template` as sent, and a call without it writes the documents with no link, so
send it each time:

```bash
loom call code.repo.set_documents --org acme --namespace code-widgets enabled:=true \
  paths:='["docs/**/*.md","README.md"]' \
  link_template='https://code.example.com/acme/widgets/blob/{commit}/{path}'
```

**A crawler or service of your own.** A source that no reader above serves, and that
keeps changing, is assigned to the account of the service that reads it, and the
service syncs it in turns:
[sync a source from a service of your own](#sync-a-source-from-a-service-of-your-own).

**History that will not change.** A corpus loaded once is sent by a script of the team's
own in batches of up to 500 documents to `knowledge.bulk_add` with `replace: true`. The
script runs again when a load was cut off
([reloading a corpus](../features/knowledge.md#reloading-a-corpus)), and
[keep what callers stored](#keep-what-callers-stored) shows a batch.

## Sync a source from a service of your own

A crawler or service the team runs keeps a source current through worker turns. A
namespace administrator assigns the source to the service's account; the service claims
a turn, uploads each document it read, and commits how far it got. Loom runs no reader
and holds no credential: the service lists and fetches. The assignment and the turn
operations are experimental ([status](../reference/status.md)).

The source is a record Loom keeps, which a `knowledge.bulk_add` load does not have:
Loom retires the copy of each document the service reports deleted, unshared or no
longer listed, keeps each copy's upstream access list when the source is assigned with
`access: mirrored`, and shows the source's status in `knowledge.source.list`. The copies
depend on the turns: by default they are withheld from every read 36 hours after the
last turn that ended without an error, and retired after seven days
([copies nobody verified](../architecture/document-sources.md#copies-of-a-connection-nobody-verified)),
so history nobody will sync again is a `bulk_add` load.

**Assign the source.** The service calls Loom as a service account whose token holds
the `writer` role on the namespace
([the service account's token](document-worker-as-a-service.md#2-mint-the-service-accounts-token)).
A namespace administrator, never the service account itself, assigns the source to it:

```bash
loom knowledge source assign --org acme --namespace team-docs --name wiki \
  --worker-subject sa:docs-crawler --reader crawler --ref wiki --generation 1 \
  --profile-digest 7df6c7caceb1be5e5cd5eb1e9d72bc4ea3aff76550859dc59ae3831d1e64b2a1 \
  --selection listed --item https://wiki.example.com --max-documents 20000
```

Loom checks the form of `reader`, `ref` and `profile_digest` and hands them back with
each turn; it reads none of the service's configuration. The service names its reader
(a lower-case letter, then up to 31 lower-case letters, digits or `_`) and its
connection to the upstream (`ref`: lower-case letters, digits and `-`), and claims with
the same reader and digest: a claim is offered only the sources whose reader and digest
it lists. The digest is any SHA-256, in lower-case hex, that the service pins, such as
the hash of its crawl configuration. `listed` names one container the service lists
on each pass, here the site's root, and `selected` names 1 to 1,000 documents; every
reader of the namespace sees these ids. A source keeps at most 2,000 documents unless
`--max-documents` says otherwise.

Keep the digest while the service reads the same thing. Assigning a held source another
digest is a revision, accepted only once a qualification turn of the revision proved it
([revisions](../architecture/source-contract.md#revisions)), and a service that runs no
qualification turns can never have a new digest approved. To move to a new digest:

1. The service lists both digests in each claim, the assigned one beside the new one,
   with `features: ["qualify_revision"]`, and on a mirrored source `qualify_canary` too.
   A claim that lists only the new digest is answered `none`.
2. A namespace administrator asks for the qualification with `knowledge.source.sync_now`,
   `qualify: true` and the new `profile_digest`.
3. On the claim whose `source` carries the new digest as `profile_digest` and a
   `qualify` with `revision: true`, the service lists nothing and puts no document but
   the access probe that `qualify` names as `canary` on a mirrored source: its
   `document_id`, with an `access` list that names the canary's `member` in `emails`
   and its `group` in `groups`, and `checked_at` as on any mirrored put
   ([the leak probe](../architecture/source-contract.md#the-leak-probe)). A put of any
   other `document_id` is refused with 422 `revision_turn`. Its last commit says `done`
   and carries a `qualification` report of the new digest at `stage: live`, each
   capability word once, the revision's contract as `revision_contract` and, once the
   probe's put answered `stored`, `canary_put: true`. Without the probe a mirrored
   source's `document_permissions` word counts as failed.
4. The administrator assigns the source again with the new `--profile-digest`, the
   other fields unchanged.

**Claim a turn.** The service sends each operation as `POST /v1/<op>` with its own
token, so for these calls `LOOM_API_KEY` holds the service account's token, not the
token of the administrator who assigned the source:

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/knowledge.source.worker.claim" \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org": "acme", "readers": ["crawler"],
       "profile_digests": ["7df6c7caceb1be5e5cd5eb1e9d72bc4ea3aff76550859dc59ae3831d1e64b2a1"]}'
```

With nothing due the answer is `status: none` with `retry_after_s`, as it is for any
caller that is not the source's service account. With `status: claimed` it carries
`claim`, the secret every later call of the turn sends, `turn_ends_in_s`, and `source`:
its `namespace` and `name`, the `items`, `full` (this turn lists everything), the
`checkpoint` the last turn committed, `excluded` (upstream ids the turn skips) and
`access`, with `permission_lag_bound_s` on a mirrored source.

**Put each document.** One `knowledge.source.worker.put` uploads one document with its
upstream id, revision, link and date:

```json
{
  "org": "acme",
  "namespace": "team-docs",
  "name": "wiki",
  "claim": "<claim>",
  "document_id": "pages/rollback",
  "revision": "41",
  "title": "Roll back a deploy",
  "source_link": "https://wiki.example.com/pages/rollback",
  "modified_at": "2024-03-04T10:15:00Z",
  "tags": ["section:deploy", "label:runbook"],
  "mime_type": "text/markdown",
  "text_sha256": "<SHA-256 of the text as UTF-8, lower-case hex>",
  "payload": "# Roll back a deploy\n\nA rollback restores the last release that passed its checks. ..."
}
```

The answer's `status` is `stored` or `unchanged`, with the copy's `source_uri`, or says
why nothing was written: `too_large`, `over_cap`, `over_budget` or `access_missing`
([what a turn uploads](../architecture/document-sources.md#a-worker-subjects-turn)). On
a source assigned with `--access mirrored`, each put also carries `access`: the
`emails`, `groups`, `domains` and `anyone` the upstream lists for the document, and
`checked_at`, when the service read them:

```json
{
  "access": {
    "emails": ["ana@example.com", "li@example.com"],
    "checked_at": "<when the service read the list, ISO 8601 with an offset>"
  }
}
```

The copy is then read only by the readers its list admits, while `checked_at` is within
the source's `permission_lag_bound_s`. A group admits nobody (`groups_not_expanded`)
unless the source is assigned with `identity_stream` and its worker reads users and
groups ([identity stream](../architecture/access-lists.md#identity-stream)), so
otherwise name each reader by email or domain. A put without `access` on a mirrored
source answers `access_missing` and stores nothing, and a put with it on any other source
is refused with 422 ([access lists on worker uploads](../architecture/access-lists.md)).

**List what Loom holds.** `knowledge.source.worker.stored` answers a page of the
source's copies, each one's `document_id`, `revision`, `content_sha256`, whether it
is `searchable` and, on a mirrored source, `access_checked_at`, when its list was read,
never its text. With `document_ids`, up to 500 ids from a page of the listing, it
answers only their copies, so the service fetches and puts only a document whose
revision Loom does not hold or whose copy is not searchable, and on a mirrored source
also one whose `access_checked_at` is older than half the claim's
`permission_lag_bound_s`: a list older than the bound admits nobody, so an unchanged
document is put again with its list read anew. Without `document_ids` it pages every
copy (send each answer's `next` back as `after` until it is empty, as a page may hold
no item), which a full turn does once to find the copies its listing no longer named. An
email thread written in parts is one item, its first part's.
Skipping what Loom holds saves calls: `put` and `commit` share one bucket per namespace,
40 calls refilled at one every two seconds by default.

**Renew a share, not the turn.** A turn ends
`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS` after its claim, 600 seconds by default,
and no call makes it longer. A listing that does not fit commits `listing: partial`
with a `checkpoint`; the source shows `importing`, and the next claim answers that
checkpoint at once. `knowledge.source.worker.renew` renews the turn's share of the
upstream's request budget, for a service that asks for one with `budget_want_rps` and
paces its upstream calls to it
([pacing](../architecture/document-sources.md#a-worker-subjects-turn)). A service that
sends no budget field paces itself.

**Commit.** Each commit carries `seq`, from 1 and rising within the turn, the
`checkpoint` the next turn resumes from (opaque, at most 4,096 bytes), and the turn's
counts so far. A commit whose `seq` Loom already holds answers `ok` and writes nothing,
so a retry is safe. The last commit says `done`, and one whose turn failed names an
`error`. After `rate_limited`, `upstream_unavailable`, `timeout`, `protocol` or
`internal`, Loom retries the source with a wait that doubles at each failure, six hours
at most. After `reconnect_required`, `tool_not_allowed`, `server_off`,
`mapping_changed` or `upstream_disabled` (the upstream's admin turned its API off; an
optional `disabled_action` says what that admin does to turn it back on), no turn starts
until a person acts on the source. A service sends `upstream_disabled` only once a claim
answer's `server_features` lists it. `access_revoked` retires every copy of the source,
and no turn starts until the source is assigned again
([turn errors](../architecture/document-sources.md#a-worker-subjects-turn)).

Removals ride a commit's `observations`. `gone` (the upstream deleted the document) and
`denied` (the service's account can no longer read it) are accepted in any turn.
`absent` (the listing did not contain it) is accepted only in a turn whose claim
answered `full: true`, of a `listed` source, from a commit that says
`listing: complete` with the `listed` of its `counts` above zero and no `error`. It is
evidence only when this turn read the listing from its start: a turn that resumed a
full listing from a checkpoint names only part of it, so it sends no `absent` and no
`absence_checked`. An `absent` from such a turn would name every copy the earlier turns
listed, and its `absence_checked` would clear a held retirement. At the end of a full
listing read whole in the turn, the service names each copy the listing did not
contain, at most 40 a commit (`LOOM_KNOWLEDGE_SOURCE_RETIRE_DOCUMENTS_PER_PASS`), and
its last commit sends `absence_checked`, which says that it compared every copy:

```json
{
  "org": "acme",
  "namespace": "team-docs",
  "name": "wiki",
  "claim": "<claim>",
  "seq": 3,
  "done": true,
  "listing": "complete",
  "counts": { "listed": 1200, "uploaded": 16, "unchanged": 1184, "absent": 2 },
  "observations": [
    { "document_id": "pages/old-runbook", "kind": "absent" },
    { "document_id": "pages/staging-notes", "kind": "absent" }
  ],
  "absence_checked": true
}
```

Loom retires those copies before it records the commit, and the answer's `retired`
counts them. A listing that no longer names more than a tenth of a source of 20 copies
or more retires none of them: the answer's `absent_held` holds the count, and the
service sends no further `absent` in that turn ([keep it clean](#keep-it-clean)).
`loom knowledge source list` shows the source's `sync`: its `status`, `verified_at`, the
end of the last turn without an error, and `removed`
([turns](../features/knowledge.md#turns)).

The Python SDK has a typed method for each operation
(`agent.client.knowledge.source_worker_claim(...)`, `.source_worker_put(...)`, …), and
so does the Go SDK (`client.Knowledge.SourceWorkerClaim`, `SourceWorkerPut`, …). To run
no turns of your own, write the reader as a class of `loom-source-sync`, which runs them
([a document worker as a service](document-worker-as-a-service.md#1-write-a-profile-and-print-its-digest)).

## Keep what callers stored

Callers of the other system got a link to open and a date to sort by. Send both with
every write, and give each source one address prefix:

```json
{
  "replace": true,
  "source_class": "imported",
  "entries": [
    {
      "source_uri": "handbook/deploy/rollback",
      "title": "Roll back a deploy",
      "content": "# Roll back a deploy\n\nA rollback restores the last release that passed its checks. ...",
      "tags": ["section:deploy", "label:runbook", "state:published"],
      "source_link": "https://handbook.example.com/deploy/rollback",
      "source_modified_at": "2024-03-04T10:15:00Z"
    }
  ]
}
```

```bash
loom call knowledge.bulk_add --org acme --namespace team-docs --data @batch.json \
  | jq -c '{written: (.written | length), unchanged}'
```

The first run of a batch of four documents writes each one. The same batch sent again
writes nothing and names every address in `unchanged`:

```text
{"written":0,"unchanged":["handbook/deploy/rollback","handbook/deploy/window","handbook/oncall/replica-lag","handbook/oncall/handover"]}
```

- **`source_link` and `source_modified_at`** are fields of `knowledge.add`,
  `knowledge.upsert`, each `knowledge.bulk_add` entry and `knowledge.ingest`. A write
  replaces a document's metadata whole, so send both with every write of a document that
  has them ([source link and source date](../features/knowledge.md#source-link-and-source-date)).
  A document the worker syncs carries the link and the date its reader reports. Each
  search hit, `knowledge.get` and each `knowledge.list` row answer both:

  ```bash
  loom call knowledge.get --org acme --namespace team-docs \
    source_uri=handbook/deploy/rollback | jq -c '{title, source_link, source_modified_at, tags}'
  ```

  ```text
  {"title":"Roll back a deploy","source_link":"https://handbook.example.com/deploy/rollback","source_modified_at":"2024-03-04T10:15:00+00:00","tags":["section:deploy","label:runbook","state:published"]}
  ```

- **Addresses.** A script chooses its documents' addresses: one prefix for each source,
  such as `handbook/`, so `uri_prefix` selects the source as a primary-key range. A
  worker source's copy lives at `source-doc:<source_id>:<sha256 hex of the document id>`,
  where the document id is the one its reader gives it, such as a site page's path. A
  caller that stored that id computes the address and reads the copy with
  `knowledge.get`, with no search
  ([reading a copy by its id](../features/knowledge.md#searching-one-source-and-reading-a-copy-by-its-id)):

  ```bash
  printf '%s' page-1 | sha256sum
  loom knowledge source list --org acme --namespace team-docs \
    | jq -c '.sources[] | {name, uri_prefix}'
  ```

  ```text
  0eb236e50de35c59c03b63629624351af778cc33fbc55a92254e3c29e58e6255  -
  {"name":"product-docs","uri_prefix":"source-doc:22140fb9-23d0-41e5-875c-db60e6d3e575:"}
  {"name":"widgets-issues","uri_prefix":"source-doc:7b0f9eb1-8ac4-4bd3-80fa-303fbc1cf49d:"}
  ```

- **Tags** carry what the other system filtered on: a label, a state, a section. Write
  them as `label:runbook`, `state:published`, `section:deploy`. The tracker feed's rows
  carry `repository:<repository>`, the issue's labels and `state:open` or `state:closed`;
  a `sitemap` profile with `path_tag_segments` tags each page `path:<segment>`.

## Search it the way the other system was searched

| The other system                  | Field of `knowledge.search`                     | Also on `knowledge.list`         |
| --------------------------------- | ----------------------------------------------- | -------------------------------- |
| A date range                      | `since`, `until`                                | Yes                              |
| Any of several labels             | `tags`                                          | Yes                              |
| Every one of several labels       | `tags` with `tags_every: true`                  | Yes                              |
| Leave a label out                 | `exclude_tags`                                  | `tags_none`                      |
| Newest first, page by page        | `order: "recent"` with `search_mode: "lexical"` | `order: "recent"`, with a cursor |
| Every word of the query           | `match: "all"`                                  | No                               |
| An exact string, such as an error | `contains`                                      | No                               |
| One source                        | `uri_prefix`                                    | Yes                              |

```bash
loom call knowledge.search --org acme --namespace team-docs query="deploy" \
  namespace_scope=this since=2024-03-01T00:00:00Z until=2024-03-31T23:59:59Z \
  | jq -c '.results[] | {source_uri, source_modified_at}'
loom call knowledge.search --org acme --namespace team-docs query="deploy" \
  namespace_scope=this tags:='["section:oncall","state:published"]' tags_every:=true \
  | jq -c '.results[] | {source_uri, tags}'
loom call knowledge.search --org acme --namespace team-docs query="replica lag alert" \
  namespace_scope=this match=all search_mode=lexical | jq -c '[.results[].source_uri]'
loom call knowledge.search --org acme --namespace team-docs query="rollback job" \
  namespace_scope=this contains=ERR_ROLLBACK_LOCKED | jq -c '[.results[] | [.source_uri, .section]]'
loom call knowledge.search --org acme --namespace team-docs query="open alert" \
  namespace_scope=this uri_prefix:='["handbook/oncall/"]' | jq -c '[.results[].source_uri]'
```

The exact string finds the one passage that holds it, with its section:

```text
[["handbook/deploy/rollback","Roll back a deploy > Steps"]]
```

A search ordered by date answers one hit a document and a `next_cursor`; send it back as
`cursor` with the same query and filters until it is `null`
([paging](../features/knowledge.md#paging-a-search-ordered-by-date)):

```bash
loom call knowledge.search --org acme --namespace team-docs query="deploy" \
  namespace_scope=this search_mode=lexical order=recent top_k=2 \
  | jq -c '{hits: [.results[] | [.source_uri, .source_modified_at]], next_cursor}'
loom call knowledge.search --org acme --namespace team-docs query="deploy" \
  namespace_scope=this search_mode=lexical order=recent top_k=2 cursor=<next_cursor> \
  | jq -c '{hits: [.results[] | [.source_uri, .source_modified_at]], next_cursor}'
```

```text
{"hits":[["handbook/oncall/replica-lag","2024-03-19T16:40:00+00:00"],["handbook/deploy/rollback","2024-03-04T10:15:00+00:00"]],"next_cursor":"eyJhdCI6MTcwOTU0NzMwMCwi..."}
{"hits":[["handbook/deploy/window","2024-02-11T08:00:00+00:00"],["handbook/oncall/handover","2023-11-30T09:30:00+00:00"]],"next_cursor":null}
```

The date compared and ordered by is the document's `source_modified_at`, or its write
time when the writer sent none ([filtering by date](../features/knowledge.md#filtering-by-date),
[ordering by date](../features/knowledge.md#ordering-by-date),
[exact matches](../features/knowledge.md#matching-every-word-or-an-exact-string)).

**From a terminal.** `loom docs search` has flags for the tags, the date range and the
date it compares, a folder, the sources, an exact text, whole or not, and the order, and
`loom docs ls --order recent` lists the documents newest first:

```bash
loom docs search 'deploy' --org acme --namespace team-docs --all-tags section:deploy \
  --all-tags state:published --since 2024-03-01 --order recent
```

**On the dashboard.** The Documents page's **Dates** button holds the list's date range,
its sort offers **Newest at the source**, and **Find a passage** has one row with the
date range and the date it compares, every tag, the sources, the order by date, every
word and an exact text, whole or not.

**Over MCP.** A toolset decides which fields a tool lists
([toolsets](../reference/mcp.md#toolsets)):

| Toolset                        | Tool                    | Lists                                                                                |
| ------------------------------ | ----------------------- | ------------------------------------------------------------------------------------ |
| `assistant`, `all`, `readonly` | `loom_knowledge_search` | Every field of the table above                                                       |
| `assistant`, `all`, `readonly` | `loom_knowledge_list`   | `since`, `until`, `tags`, `uri_prefix`, `order`, `cursor`                            |
| `assistant`                    | `loom_search`           | `tags`, `tags_every`, `exclude_tags`, `since`, `until`, `order`, `match`, `contains` |
| `core`, `all`, `readonly`      | `loom_search`           | `tags`, `tags_every`, `exclude_tags`, `since`, `until`, `contains`                   |
| `tasks`                        | `loom_search`           | `tags`, `since`, `until`, `contains`                                                 |
| `coding`                       | `loom_search`           | `tags`, `contains`                                                                   |

On `assistant`, `loom_search` reads only the connection's default namespace
([the assistant toolset](../reference/mcp.md#the-assistant-toolset)). On every toolset
except `assistant` and `recall`, an agent can pass other fields through `loom_op`
with the operation and its arguments.

```json
{
  "op": "knowledge.search",
  "arguments": {
    "org": "acme",
    "namespace": "team-docs",
    "namespace_scope": "this",
    "query": "deploy",
    "search_mode": "lexical",
    "order": "recent",
    "since": "2024-03-01T00:00:00Z"
  }
}
```

**Counts by tag and month.** This example requires `LOOM_CH_ANALYSIS_ENABLED=true`.
`insights.query` answers a count in SQL over the tables
`insights.catalog` lists, held to the token's org and namespace
([the analysis op](../architecture/assistant.md#the-analysis-op)). Its `documents` table
has one row for each live document, with `tags` and `dated_at`:

```bash
loom call insights.query --org acme --namespace team-docs \
  sql="SELECT tag, toStartOfMonth(dated_at) AS month, count() AS documents FROM documents ARRAY JOIN tags AS tag WHERE tag LIKE 'section:%' GROUP BY tag, month ORDER BY month, tag" \
  | jq -c '.rows[]'
```

```text
["section:oncall","2023-11-01",1]
["section:deploy","2024-02-01",1]
["section:deploy","2024-03-01",1]
["section:oncall","2024-03-01",1]
```

## Keep it clean

**Exclude one document.** Deleting the copy of a document a source syncs does not keep
it out: the next turn uploads it again. `knowledge.source.exclude` puts the document on
the source's exclusion list, retires its copy and keeps every later turn from storing
it. The document is named by its copy's `source_uri`, as a search hit shows it, and
`--remove` lets it back in
([excluding documents from a source](../features/knowledge.md#excluding-documents-from-a-source)):

```bash
loom knowledge source exclude --org acme --namespace team-docs --name widgets-issues \
  --id source-doc:7b0f9eb1-8ac4-4bd3-80fa-303fbc1cf49d:0eb236e50de35c59c03b63629624351af778cc33fbc55a92254e3c29e58e6255
```

An address that is no live copy of the source is refused with 422 and nothing is
written. On the dashboard, a copy's row menu on the Documents page has **Exclude from
its source…**. A document a script loaded is removed with `knowledge.delete` and left
out of the script's next batch: a reload touches only the addresses a batch names.

**A held retirement.** A listing that comes back short, as after a filter changed at
the source, would retire every copy it no longer names. Loom holds that retirement when
it is more than a tenth of a source of 20 documents or more: every copy is still served,
and `loom knowledge source list` prints the count on standard error, with the command
that accepts the loss:

```text
HELD widgets-issues: 500 of 1000 documents are no longer listed and were not retired. Check the source, then accept the loss: loom knowledge source sync-now --namespace team-docs --name widgets-issues --accept-absent
```

Check the source first. When its listing recovers, the next full turn clears the count
and nothing is retired. When the documents did leave the source, accept the loss as the
subject that assigned the source, or on the dashboard with the source's **Accept the
loss…**; the next full turn retires every copy the listing no longer names
([a held retirement](document-worker-as-a-service.md#a-held-retirement)):

```bash
loom knowledge source sync-now --org acme --namespace team-docs --name widgets-issues \
  --accept-absent
```

**Replaced versions.** Each reload and each synced change replaces a version. For a
document of the class `imported`, which a synced copy has and a load declares with
`source_class: "imported"`, the replaced versions are deleted
`LOOM_KNOWLEDGE_RETIRED_VERSION_PURGE_SECONDS` after each was replaced, seven days by
default, and those of a deleted document 90 days after its delete. A document of any
other class keeps its replaced versions until an erasure or an opt-in retention TTL
removes them
([how long a replaced version is kept](../features/knowledge.md#how-long-a-replaced-version-is-kept)).

**Sync after each feed run or deploy.** A table source is due on an interval and a
sitemap source once a day by default. To copy a change at once, call `knowledge.source.sync_now`
from the job that fills the table or deploys the site, after each run; the dashboard's
control is the source's **Sync now**:

```bash
loom call knowledge.source.sync_now --org acme --namespace team-docs name=widgets-issues \
  | jq -c .
```

```text
{"name":"widgets-issues","enabled":true,"starts_after":"","copies":"kept"}
```

## Check it before cut-over

Keep a fixed list of questions, each with the documents the other system ranked for it,
and replay it against Loom. `loom parity run` reads a recording of those questions and
an id map that gives each of the other system's documents its Loom address, sends
`knowledge.get` and `knowledge.search` under a viewer token, writes nothing and calls no
model, except under `--op search.query` below
([parity replay](../benchmarks/running.md#parity-replay)).

Each question is read at its `recorded_at`, so a document Loom stored after that time is
not found. Record the questions once the corpus is loaded, or pass `--as-of` with a time
after the load. Run the replay with a viewer service account's token in `LOOM_API_KEY`: a
token that holds any other role is refused before the first query.

```bash
loom parity run --recording recording.jsonl --map idmap.csv \
  --server "$LOOM_BASE_URL" --out ./parity
```

```text
parity: phase 1: 2 of 2 queries
parity: phase 2: 2 of 2 queries
parity: pass
  parity/parity-report.json
  parity/parity-report.md
```

- **Phase 1** reads each mapped address and counts the documents that are present,
  missing and unmapped: a document the other system returned and Loom lacks shows here,
  before any ranking is compared.
- **Phase 2** runs each question and compares Loom's first documents with the recorded
  ranking: recall, overlap and, for a question that asks for an identifier, each
  expected document Loom missed.
- **Per source.** Keep one recording for each source and replay each: a report counts
  by principal and class, so a source whose filter or reach is wrong fails in its own
  report.
- **What an agent's search finds.** `--op search.query` runs phase 2 through the
  knowledge section of `search.query`, the search agents call, ranked by its defaults,
  and reads both phases at the present time instead of each `recorded_at`, with no
  `known_as_of`. Its defaults include the deployment's default reranker, so each search
  calls a model, once per question and namespace, when that reranker is a model.
- The exit code is 0 when every gate passes and 1 when one fails, so the replay runs as
  a job.

Run the same recording again 90 days after cut-over. `--as-of` takes the time of that
run, ISO 8601 with an offset, so every question reads the corpus as it is then and not
as it was when the question was recorded:

```bash
loom parity run --recording recording.jsonl --map idmap.csv \
  --server "$LOOM_BASE_URL" --as-of <time> --out ./parity-later
```

## What Loom does not read

- **Chat history outside named public channels.** A chat source reads the public
  channels it names. Private channels, direct messages, group messages and file contents
  are never read ([what is read](slack-channels.md#what-is-read)).
- **Pull request discussions as documents.** The tracker feed composes one document for
  each issue and none for a pull request.
- **A whole page-store workspace as one source.** A source of a page store names the
  pages and databases it reads, each shared with the source's integration
  ([document sources](../features/knowledge.md#document-sources)).
- **Pages behind a sign-in.** The `sitemap` reader sends no credential and reads only
  the pages the sitemap names
  ([what the reader does not read](document-worker-as-a-service.md#what-the-reader-does-not-read)).

## Related

- [Knowledge documents](../features/knowledge.md)
- [A document worker as a service](document-worker-as-a-service.md)
- [Maintain a tracker record of a code host's issues](../features/tracker/github-feed.md)
- [Unified search: tag filters](../features/unified-search.md#tag-filters)
- [The assistant toolset](../reference/mcp.md#the-assistant-toolset)
