# Run mapped live operations

A mapped live source is a set of named reads that the
[MCP source worker](../architecture/mcp-source-worker.md#live-operations) sends to an
upstream: each operation is one HTTP request to the upstream's origin or one tool call of
its MCP server, written in a live profile the operator mounts on the worker. Loom holds no
upstream credential and reaches no upstream for a mapped source. It stores the operations'
definitions, approved by digest, and sends each call to the worker's configured route as
one signed grant. Agents call the operations with `live.query` like any other live
operation ([live queries](../features/live-queries.md)).

A mapped source needs the Postgres storage authority (`LOOM_STORAGE_AUTHORITY=postgres`)
and the worker routes file (`LOOM_KNOWLEDGE_SOURCE_WORKER_ROUTES_FILE`). The steps below
use a public status endpoint at `https://status.example.com` for the organization `acme`,
read by a source named `status` in the namespace `ops`.

## The operator's three files

1. **The live profile**, a JSON file under `/etc/loom-source-worker/live/` on the worker:
   the organizations it serves, the one origin every operation goes to, the transport
   (`http`, or `mcp` with `mcp_path`), the service records, [service
   headers](#service-headers) or a [credential block](#a-credential-block), and the
   operations (`live_ops`). It holds no secret. A profile with a `connected` or `obo`
   operation also names `account_profile`, the digest of an approved profile of the
   worker's configuration at the same origin, whose person accounts those operations
   read with; the worker refuses to load it without one.

   ```json
   {
     "organizations": ["acme"],
     "origin": "https://status.example.com",
     "transport": "http",
     "service_records": { "acme": "5f0c1c8e-6d8e-4a4e-9a51-3c1d2f7b8a90" },
     "live_ops": [
       {
         "name": "service_status",
         "description": "The state of one service and its open incidents.",
         "kind": "get",
         "call": {
           "path": ["v1", "services", { "$param": "id" }],
           "query": { "verbose": { "$param": "verbose" } }
         },
         "parameters": {
           "type": "object",
           "properties": {
             "id": { "type": "string", "maxLength": 64 },
             "verbose": { "type": "boolean" }
           },
           "required": ["id"],
           "additionalProperties": false
         },
         "golden": { "id": "api", "verbose": false },
         "columns": [
           { "name": "state", "path": "$.state" },
           { "name": "updated_at", "path": "$.updated_at", "type": "datetime" },
           { "name": "incidents", "path": "$.incidents", "type": "integer" }
         ],
         "deadline_s": 5
       },
       {
         "name": "find_incidents",
         "description": "The incidents whose title holds a phrase, the newest first.",
         "kind": "search",
         "call": {
           "method": "POST",
           "path": ["v1", "incidents", "search"],
           "body": { "text": { "$param": "query" } },
           "read_post": true
         },
         "result_path": "$.incidents",
         "parameters": {
           "type": "object",
           "properties": { "query": { "type": "string", "maxLength": 200 } },
           "required": ["query"],
           "additionalProperties": false
         },
         "golden": { "query": "outage" },
         "columns": [
           { "name": "id", "path": "$.id" },
           { "name": "title", "path": "$.title" },
           { "name": "url", "path": "$.url" }
         ],
         "item": { "id": "id", "title": "title", "url": "url" }
       }
     ]
   }
   ```

   The upstream's search endpoint takes a `POST`, which the worker sends only when the
   operation marks it a read (`read_post`) and Loom only once an admin attests it
   ([set and approve](#set-and-approve-the-spec)).

2. **The worker's `config.json`**, with `"live_ops": true`, which turns on the worker's
   live operation route and makes it read the profiles in that directory.

3. **Loom's routes file**: under the worker's entry, the organization's profile list holds
   the live profile's digest with `"modes": ["live"]` and `"live_ops": true`. A source
   whose operations read as a person also needs the account profile there, an approved
   profile at the same origin with the `live` mode.

   ```json
   {
     "version": 1,
     "workers": [
       {
         "worker_id": "83d061b4-2542-4db7-adc0-4b81b3280c08",
         "origin": "https://source-worker.example.com",
         "issuer": "source-grants",
         "trust_ca_file": "worker-ca.pem",
         "client_certificate_file": "loom-client.pem",
         "client_key_file": "loom-client.key",
         "grant_key_file": "grant.key",
         "profiles": {
           "acme": [
             { "digest": "<the live profile's digest>", "modes": ["live"], "live_ops": true }
           ]
         }
       }
     ]
   }
   ```

The worker prints a profile's digest offline, from the installed worker version and the
intended files (`live_profile_digests`, in the worker's README). The digest leaves out
`service_records`, so a record for one more organization changes no digest Loom approved.

### Service records

A `service` operation is sent with the record the profile's `service_records` names for
the caller's organization: an operator's record owned by `service`, bound to the worker,
the organization and the live profile's digest. A public endpoint takes an `anonymous`
record, which sends no token; an endpoint behind a token takes a `bearer` record for the
profile's `bearer_audience`. A `none` operation reads no record and sends no credential.

```json
{
  "binding": {
    "worker_id": "83d061b4-2542-4db7-adc0-4b81b3280c08",
    "org": "acme",
    "owner": "service",
    "connection_id": "5f0c1c8e-6d8e-4a4e-9a51-3c1d2f7b8a90",
    "generation": 1,
    "profile_digest": "<the live profile's digest>"
  },
  "state": "active",
  "auth": "anonymous"
}
```

### Service headers

An upstream that takes its keys in named headers in place of a bearer token, sometimes
two of them such as an API key and an application key, takes `service_headers` in place
of `service_records`, with the `bearer_audience` of their records. Each of its one to
four headers names, for each organization, the record whose token the worker sends in
that header:

```json
{
  "organizations": ["acme"],
  "origin": "https://metrics.example.com",
  "transport": "http",
  "bearer_audience": "https://metrics.example.com/api",
  "service_headers": {
    "X-Api-Key": { "acme": "0b6f2a4e-1c3d-4e5f-8a9b-0c1d2e3f4a5b" },
    "X-Application-Key": { "acme": "7d8e9f0a-2b3c-4d5e-9f6a-1b2c3d4e5f6a" }
  },
  "live_ops": [
    {
      "name": "monitor_state",
      "description": "The state of one monitor.",
      "kind": "get",
      "call": { "path": ["v1", "monitors", { "$param": "id" }] },
      "parameters": {
        "type": "object",
        "properties": { "id": { "type": "string", "maxLength": 64 } },
        "required": ["id"],
        "additionalProperties": false
      },
      "golden": { "id": "api-latency" }
    }
  ]
}
```

- Each record is a `bearer` service record for the profile's `bearer_audience`, as
  above. The worker reads every record before it sends anything, in the order the
  profile writes the headers, and the first that fails gives the answer: a header
  that names no record for the organization, or a refused record, answers `denied`; a
  missing, deleted or expired record answers `reconnect`; and nothing goes upstream.
- A `service` operation sends the headers and no `Authorization` header, to the
  profile's origin alone; a `401` answers `reconnect` and is not sent again.
- A profile does not load when a service header is named `Authorization`,
  `Proxy-Authorization` or `Cookie`, names a header a request sets itself (`Host`,
  `User-Agent`, `Accept`, `Accept-Encoding`, `Content-Type`, `Content-Length`,
  `Transfer-Encoding`, `Mcp-Protocol-Version`, `Mcp-Session-Id`) or one an operation's
  call names, in any spelling, or when it names service headers beside service records
  or a credential block.
- The digest holds the header names and leaves their records out, so a record for one
  more organization changes no digest Loom approved, and a renamed header does.

### A credential block

An upstream whose service credential is a short-lived token minted from a long-lived
secret, such as an OAuth client's or a GitHub App's installation token, which lasts an
hour, takes a `credential` block in place of `service_records`, `service_headers` and
`bearer_audience`.
The worker mints the token itself and sends it with every `service` operation of the
profile, so no record expires under it:

```json
{
  "organizations": ["acme"],
  "origin": "https://api.example.com",
  "transport": "http",
  "credential": {
    "kind": "github_app",
    "token_url": "https://api.example.com/app/installations/4242/access_tokens",
    "client_id": "Iv1.0123456789abcdef",
    "key_file": "/run/loom-source-worker/credentials/status-app-key.pem"
  },
  "live_ops": [
    {
      "name": "service_status",
      "description": "The state of one service.",
      "kind": "get",
      "call": { "path": ["v1", "services", { "$param": "id" }] },
      "parameters": {
        "type": "object",
        "properties": { "id": { "type": "string", "maxLength": 64 } },
        "required": ["id"],
        "additionalProperties": false
      },
      "golden": { "id": "api" }
    }
  ]
}
```

The block is the one a service profile takes, of kind `client_secret`,
`private_key_jwt` or `github_app`
([client credentials](document-worker-as-a-service.md#client-credentials)). It names
files and identifiers only, and the profile's digest covers it. A profile that names
the block and `service_records`, `service_headers` or `bearer_audience` does not load.

- The worker holds one token per profile, in its memory alone, shared by every call. It
  mints the token before the first request and again five minutes before it expires,
  and reads the block's file again at each mint, so a rotated secret or key needs no
  restart.
- An origin that answers `401` is asked once more with a token minted again; a second
  `401` answers `reconnect`. A token endpoint that refuses the client, a file that
  cannot be read, and a GitHub App grant that holds any permission but `read` answer
  `reconnect` too.
- The token serves every organization the profile names. Organizations that read with
  credentials of their own each take a service record, or a profile of their own.

### Read a feed

An operation with `"result": "feed"` reads its answer, an HTTP body or a tool's one
text, as an RSS 2.0 or Atom feed, and answers one row per entry: its `columns` read an
entry's keys by path, such as `$.title`, and with no columns each row holds the entry's
JSON in one `value` cell. [Feeds](../features/live-queries.md#feeds) has an example. An
operation that names another `result` answers a feed as it answers any other text.

| Key         | RSS 2.0 `<item>` | Atom `<entry>`                                                        |
| ----------- | ---------------- | --------------------------------------------------------------------- |
| `id`        | `<guid>`         | `<id>`                                                                |
| `title`     | `<title>`        | `<title>`                                                             |
| `link`      | `<link>`         | The `href` of the first `<link>` whose `rel` is `alternate` or absent |
| `published` | `<pubDate>`      | `<published>`                                                         |
| `updated`   | null             | `<updated>`                                                           |
| `summary`   | `<description>`  | `<summary>`, else `<content>`                                         |

- A key is null where the entry holds no such element. Only the format's own elements
  count, as children of the item or entry: an extension element such as `media:title`
  or an `atom:link` in an RSS item, or a title inside an Atom entry's `<source>`, fills
  nothing, and the first of two elements wins.
- A date, RFC 822 or RFC 3339, reads as ISO 8601 in UTC with `Z`, for a `datetime`
  column. A time without an offset reads as UTC, and a date in neither format is null,
  not an error.
- HTML, an RSS `<description>` or an Atom text of type `html` or `xhtml`, reads as
  Markdown text, as the page reader writes a page, under its rules
  ([HTML conversion](../architecture/source-mapping.md#html-conversion)): headings,
  lists, tables and code blocks stay, a header, footer, navigation, aside or form is
  dropped, and only the `<main>` or `<article>` is read when there is one. Other text
  is kept as written. Each value loses the white space around it.
- The worker refuses a feed that declares a document type, before anything the
  declaration holds is read, so no entity is expanded and none is fetched. That feed, a
  document that is not well-formed XML and one whose root is neither `<rss>` nor Atom's
  `<feed>` answer `unavailable: upstream_error` ([answers](#answers)).
- The worker parses at most the operation's `max_result_bytes`, past which the call is
  `cut_off: bytes`, and reads at most 1,001 entries. The rows keep `max_rows` and the
  reply's byte bound as any operation's do, and the answer reads `truncated` when some
  are left out.
- A feed operation names no `result_path`. Its HTTP request reads text and sends
  `Accept: text/*`; an upstream that answers only a feed type takes it in the call's
  `headers`, such as `"headers": { "Accept": "application/rss+xml" }`.

## Register the source

A namespace admin adds the source with the worker and the live profile, by digest:

```bash
loom live source add --namespace ops --name status --engine mapped \
  worker_id=83d061b4-2542-4db7-adc0-4b81b3280c08 \
  profile_digest='<the live profile digest>'
```

The command sends no credential: with `--engine mapped`, `--credential-file` or
`--credential-env` exits 2 before anything is read or sent.

- `account_profile_digest`: the approved profile whose person accounts the source's
  `connected` and `obo` operations read with. It must be the live profile's
  `account_profile`: the worker refuses a call whose account is on another profile.
- `placement_values`: up to 256 values of an operation's placement column whose rows the
  source returns ([answers](#answers)).
- `credential_mode`: `connected` or `obo` makes the add check the account profile (item
  3). It sets no operation's mode: each operation runs under its own, `service` when it
  names none.

A mapped source takes no `host`, `port`, `secure`, `database`, `login`, `credential`,
`objects`, `replica_hosts`, `cluster_reads`, `attested_objects`, `value_columns`,
`required_filters`, `ad_hoc_sql` or `promql`, and a ClickHouse source takes none of the
four fields above. It seals no credential and names no host, so it adds no host to the
outbound host list.

Before anything is checked or stored, the add answers 422 with `reason`
`engine_unavailable` on a deployment without the Postgres storage authority, and when no
route of the routes file names the `worker_id`. Then Loom runs the checklist, which sends
nothing to the worker:

| Item                         | What must hold                                                                                                                           |
| ---------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| 1 `worker_configured`        | The routes file names the worker.                                                                                                        |
| 2 `profile_approved`         | The routes file approves the live profile for the organization (`live_ops: true`).                                                       |
| 3 `account_profile_approved` | When `account_profile_digest` is set or the source's mode is `connected` or `obo`: the account profile is approved with the `live` mode. |
| 4 `golden`                   | At approval: each operation's golden call answers its declared columns ([set and approve](#set-and-approve-the-spec)).                   |

A failing item answers 422 with `reason` `checklist` and stores nothing. A passing source
reads `check_state: pending` until a namespace admin approves its spec. The
`live_registration_check` worker runs items 1 to 3 again on its schedule and keeps item 4
as the approval left it. A re-add that leaves the options out keeps them. A re-add that
names another `worker_id`, `profile_digest` or `account_profile_digest` moves the source:
its golden check never ran there, so the approved spec waits for approval again, and calls
read `unavailable: registration_refused` until an admin approves it.

## Set and approve the spec

The spec holds the same operation objects as the live profile, as `live_ops`. An
operation whose call is a `POST`, here `find_incidents`, runs only when the admin attests
that it only reads, with `attest_read_posts`:

```bash
jq '{live_ops: .live_ops}' status-profile.json > status-spec.json
loom live source set-spec --namespace ops --name status --spec-file status-spec.json \
  'attest_read_posts:=["find_incidents"]'
```

Without the attestation, the set answers 422 with `reason` `attestation_missing` and the
`operation` it names, and stores nothing. A stored spec therefore holds a `POST` only
once attested, and `live.source.list` shows it as `attested`.

Loom reads what an operation's call surface needs: its `name`, `kind`, `credential_mode`
(`service` when unset), parameter schema, `columns`, `item`, `golden` and `cache_ttl_s`.
The worker validates the rest, the call above all. A spec holds 1 to 32 operations and at
most 64 KiB of JSON as the worker spells it (UTF-8, sorted keys, no spaces), Loom's own
bound on a whole spec. It is refused with `reason` `spec_invalid` and `findings` when:

- it holds a key other than `live_ops`, such as a database spec's `operations`;
- the parameter schema is not an object of declared properties, or uses a keyword other
  than `type`, `properties`, `required` and `additionalProperties`;
- a parameter is not a string (`maxLength`), a string `enum`, an integer or number
  (`minimum`, `maximum`) or a boolean, or uses another keyword such as `pattern` or `$ref`;
- a `get` operation takes no required string `id`, or a `search` operation no required
  string `query` or no `item`;
- an `item` role names a column the operation does not declare;
- the golden parameters do not bind to the schema;
- two operations share a name.

A `search` operation also answers `search.query` with `live: true` when the search's
words alone can call it: it takes no required parameter but `query`, and its `item` roles
name a `url` column. Each hit reads its id, title and link from the columns the `id`,
`title` and `url` roles name
([search operations](../features/live-queries.md#search-operations)).

Each operation is stored with its object as written, so the digest an approval pins and
the digest the worker checks (`op_sha256`, the SHA-256 of the object in canonical JSON)
are computed over the same bytes.

The set prints the spec's digest and the command that approves it:

```bash
loom live source approve --namespace ops --name status --digest '<digest>'
```

Approval runs item 4: each operation once with its golden parameters through the worker,
at most `limits.max_in_flight` at once, within 60 seconds. A `service` or `none`
operation names the approving caller's principal set as its requester. A `connected` or
`obo` operation runs with the approving admin's own account on the account profile, so
an admin connects their own account there before approving. A failing call answers 422
with `reason` `check_failed`, naming the operation and its code, with that code's fix in
the check item's `statement`, and the approved spec keeps serving:

| Code                    | Cause                                                                                                                      |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `mapping_changed`       | The worker holds the operation under another definition, or the tool changed upstream.                                     |
| `denied`                | The worker refused the grant, the profile, the mode or the record.                                                         |
| `reconnect`             | The account needs connecting again.                                                                                        |
| `columns_missing`       | The answer's column names are not the declared ones, in order.                                                             |
| `cut_off`               | The answer passed the operation's `max_result_bytes`: narrow the golden parameters.                                        |
| `upstream_error`        | The upstream failed.                                                                                                       |
| `timeout`               | The call did not answer within the check's time.                                                                           |
| `no_account`            | A person's operation, and the approving admin has no active account on the profile.                                        |
| `golden_params_invalid` | The golden parameters no longer bind to the operation's parameters, or the worker's schema refuses them; nothing was sent. |

## Credential modes

Each operation names whose credential it is sent with:

| Mode        | The call is sent with                                                                                  |
| ----------- | ------------------------------------------------------------------------------------------------------ |
| `service`   | The profile's service record or minted token; the grant names the caller's principal set as requester. |
| `none`      | No credential.                                                                                         |
| `connected` | The person's own account on the account profile.                                                       |
| `obo`       | The person's own account, with the bot acting for them named in the grant.                             |

Whom a call reads as is the caller's: each person reads with their own account, and the
call sends nothing when the caller may not read as one:

- A `connected` call runs only in the person's own sign-in session, or under the
  personal agent token they minted for their own agent with `live_accounts`. Any other
  request that carries a person, such as another token they minted or a bot reading for
  them under a delegation or acting for them, reads `skipped: owner`, and a request with
  no person behind it, such as a bot's own token, reads `skipped: identity`.
- An `obo` call runs in the person's own sign-in session, under their personal agent
  token with `live_accounts`, and for a bot holding the person's delegation; the grant
  names the agent or the bot as acting for them. A bot alone, another token of the
  person, or a bot acting for a person without a delegation, reads `skipped: identity`.
- A person with no active account on the account profile, or whose account the worker
  says needs connecting again, reads `skipped: identity`.
- A request cut to an audience reads `skipped: audience`: an account reads as one person,
  never for an audience.

## Answers

Each call draws one call of the operation's kind from the source's upstream budget before
it is sent. An upstream's 429 reads `rate_limited` with `retry_after_s`, and a call inside
the pause reads `rate_limited` without being sent. The budget is the source's, so a 429
from one person's call pauses that kind of call for every caller of the source.

The rows come in the declared columns: `integer` as `Int64`, `number` as `Float64`,
`boolean` as `Bool`, every other type as `String`; an operation with no columns answers
each element as JSON in one `value` column, a null element as null. An operation with an
`item` also answers each row as an item, addressed
`live:<namespace>/<source>/<operation>/<id>`.

When an operation's `item` names a `placement` column, a row whose placement value is not
one of the source's `placement_values` is withheld and counted as unplaceable. With no
values declared, every row of such an operation is withheld.

| `status`      | `reason`          | Cause                                                                                                                                                                                                                                                         |
| ------------- | ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `refused`     | `mapping_changed` | The approved definition no longer matches the worker's or the upstream's; nothing was sent ([a changed tool](#a-changed-tool)).                                                                                                                               |
| `refused`     | `param_invalid`   | The worker's schema refused the parameter named in `rewrite`; nothing was sent.                                                                                                                                                                               |
| `cut_off`     | `bytes`           | The upstream's answer passed the operation's `max_result_bytes`, and no rows are answered; or the rows passed Loom's own bound on one result (`live_result_max_bytes`) or on the live rows the server holds at once, and the rows read up to it are answered. |
| `cut_off`     | `deadline`        | The request's deadline, or the worker's, passed.                                                                                                                                                                                                              |
| `skipped`     | `budget`          | The worker's read slots were full; the call waited until its deadline for a slot among the organization's or the source's calls in flight (`limits.max_in_flight`); or the server held as many live rows as it may before the first row was read.             |
| `unavailable` | `upstream_error`  | `class` `access_denied` (the worker refused the call), `limit` (the parameters are past what one grant carries) or `columns_mismatch`.                                                                                                                        |
| `unavailable` | `upstream_error`  | No `class`: the upstream or the worker failed, or the worker did not answer. The call is sent once more while the leg has time left, with a second draw from the budget, so an attested `POST` can reach the upstream twice.                                  |

## A changed tool

When the upstream changes an operation's tool or endpoint, the worker answers
`refused: mapping_changed` and calls nothing until both the operator and an admin approve
the new definition:

1. The operator writes the new mapping in a new live profile file and mounts it beside the
   old one, then adds the new profile's digest to the routes file beside the old one.
2. The admin re-adds the source with the new `profile_digest`, sets the spec with the new
   operation objects and approves its digest. The golden check fails with
   `mapping_changed` while the worker does not hold the new definition, so an approval
   never pins one it has not mounted.
3. The operator removes the old profile and its routes file entry.

Calls read `refused: mapping_changed` until the re-add, and
`unavailable: registration_refused` from the re-add until the admin approves the new spec.

## Call it

```bash
loom live query ops/status/service_status id=api
```

The call answers one row with `state`, `updated_at` and `incidents`. `live.source.list`
shows each operation with its `credential_mode`, its parameters and, for a `POST`,
`attested`, and the source's catalogue card names whose credential each operation reads
with. `find_incidents` also answers `search.query` with `live: true`, as the source's leg
`live:status`.
