# Source read mapping

A read mapping is a JSON document that tells the source worker's mapped reader which
tools of a protocol server, or which HTTP requests to an upstream's API, list a source's
documents, fetch one and show that one was removed. This page states the format, the
three rules that set it apart from the live read's tool mapping, what the reader answers
in each case, the turn in which the sync engine runs a reader, and how a server's results
are recorded as test fixtures.

The reader and the engine are libraries of the worker package. No route of the
[source worker](mcp-source-worker.md) calls them: a live read uses the tool mapping of
the source worker's MCP client (`source_worker/loom_source_worker/mcp_client.py`), which
this format does not replace.

The engine runs a second reader beside the mapped one:
[the sitemap reader](#the-sitemap-reader) reads a public site over HTTPS, with no
mapping and no tool channel.

## Source entry points

- `source_worker/loom_source_worker/mapping.py`: the `Mapping` model, `load`, `digest`
  (the mapping's identity), `definition_digest` (the digest a tool is pinned by) and
  `fill` (an argument template with its values).
- `source_worker/loom_source_worker/mapping_budget.py` (`check`, `MappingRefused`): the
  [complexity budget](#the-complexity-budget) `load` holds a mapping to first.
- `source_worker/loom_source_worker/spec_check.py` (`check_mapping`,
  `check_profile`): the offline checks of `loom-source-sync spec-check` and
  `qualify`, which name each key the format, the budget or the credential rule refuses
  by its JSON path.
- `source_worker/loom_source_worker/jsonpath.py` (`parse`, `select`): the JSON paths of
  [version 2](#version-2).
- `source_worker/loom_source_worker/mapping_read.py`: how the reader reads a result
  through a mapping: its paths, its dates (`date_of`), the revision that carries a link
  (`effective_revision`), the one transport of a mapping's calls (`transport`) and the
  error state an answer matches (`error_state`). The request an HTTP call sends
  (`request_target`, `request_headers`), a tool result's bound (`sized`) and an answer's
  value (`result_value`) are shared with the live operations of the source worker.
- `source_worker/loom_source_worker/link_pattern.py` (`check`, `link_id`): the
  `link_pattern` template ([ids, links and moves](#ids-links-and-moves)).
- `source_worker/loom_source_worker/readers/mapped.py` (`MappedReader`, `Binder`):
  lists, fetches and checks removals through a mapping, over the binder that sends each
  call ([transports and deadlines](#transports-and-deadlines)).
- `source_worker/loom_source_worker/readers/mcp_mapped.py` (`McpBinder`, `McpSite`):
  each call a tool call, through a `ToolCaller`; and
  `source_worker/loom_source_worker/readers/http_mapped.py` (`HttpBinder`, `HttpSite`):
  each call an HTTP request to the profile's origin.
- `source_worker/loom_source_worker/upstream_http.py` (`PinnedOrigin`, `classify`,
  `Spacing`): the one HTTP call to an upstream origin and when each request starts and
  ends, and `upstream_mcp.py` (`McpSession`): the minimal protocol session a service
  opens over it.
- `source_worker/loom_source_worker/readers/sitemap.py` (`SitemapSite`,
  `SitemapReader`): lists a site's sitemap and fetches its pages, and
  `readers/html_text.py` (`to_markdown`, `DROPPED_KINDS`): a page's title, its text
  and the elements the text left out ([HTML conversion](#html-conversion)).
- `source_worker/loom_source_worker/readers/table.py` (`TableSource`, `TableReader`):
  lists and fetches the rows of a table over ClickHouse's HTTP interface.
- `source_worker/loom_source_worker/sync_types.py`: `SourceReader`, `ToolCaller`, the
  values they exchange and `ReaderError` with its codes.
- `source_worker/loom_source_worker/sync.py` (`run_turn`, `SyncLimits`, `TurnReport`):
  the sync engine, one turn of one source a call.
- `source_worker/loom_source_worker/sync_binding.py`: `SyncBinding`, the source a claim
  answered, and `SyncBackend`, which supplies its reader.
- `source_worker/loom_source_worker/loom_client.py`: `LoomOps`, the six turn ops, and
  `ToolCallerLoom`, which sends them through the server's generic op tool.
- `source_worker/loom_source_worker/host_backend.py` (`HostBackend`) and `host.py`
  (`run_once`, `HostLimits`, `HostState`, `RunSummary`): the backend and the run of a
  worker beside an account host
  ([the host backend](mcp-source-worker-boundary.md#the-host-backend)).
- `source_worker/qualification/record_mapped.py`: the recorder, and `Replay`, which
  answers a reader from a recording.
- `source_worker/qualification/stand_in_channel.py` (`Channel`, `Stdio`): a stand-in for
  an account host's tool channel over a server started as a local process.
- `source_worker/mappings/wiki.json`: the reference mapping, for an open-source wiki's
  protocol server.

## Invariants

- The reader holds no credential and no organization. The `ToolCaller` it is given is
  its whole reach.
- A mapped tool that is missing from the server's tool list, lacks `readOnlyHint: true`
  or has another digest than the pinned one refuses with `mapping_changed` before any
  call. Nothing is listed or fetched.
- A document is never returned short. A result over a size bound, or one that holds the
  mapping's truncation marker, refuses with `too_large`.
- A result the mapping cannot read refuses with `protocol`. No value is guessed.
- Only values the mapping names reach a call: the document id, the cursor, the time and
  the scope, each at its placeholder.
- The reader reports no absence. A page's `gone` list names only items its listing's
  `tombstone` marks removed, and `complete` is true only on the last page of an
  unfiltered listing that the mapping declares complete and that one call read from its
  start.
- `removed` answers `gone` only for a `tombstone` the mapping declares, or for the
  mapped not-found answer when the scope answered the same reader before that answer
  and answers it again after.
- The engine retires nothing on a version 2 mapping's removals until the claim names
  the word that proves them.
- The engine is the only caller of a reader and of the Loom client, and a reader imports
  neither. The engine acts only on the source its claim answered.
- The engine sends one op at a time, holds one document in memory and at most one batch
  of uploads (`batch_entries` documents, 16 MiB of JSON or the channel's cap), writes
  no file, keeps no sync state between turns and logs no claim, title or text.
- The engine reports no removal without evidence, and sends no op after a lost claim.

## The format

`load` holds the file to the [complexity budget](#the-complexity-budget), then parses
version 1 or [version 2](#version-2) and refuses a key the format does not name.
`digest` is the SHA-256 of the mapping's canonical JSON, so key order, whitespace and a
key written as `null` do not change it. A fetch without `tags_path` or an
`access_*_path` is hashed without that key, and a key version 2 added is hashed only
when it holds another value than its default, so every version 1 mapping keeps the
digest its sources are approved on, and a version 2 mapping keeps its own when it writes
a default out.

| Key            | Value                                                                                   |
| -------------- | --------------------------------------------------------------------------------------- |
| `version`      | `1` or `2`                                                                              |
| `link_origins` | The `https://host[:port]` origins a returned link may have                              |
| `limits`       | `max_result_bytes`, `max_text_bytes` (at most 4,000,000), `max_pages_per_turn`          |
| `fetch`        | The tool that reads one document                                                        |
| `list`         | The tool that lists the scope; without it the source is its selected items              |
| `removed`      | `mode` (`listing`, `fetch_not_found` or `none`) and, for `fetch_not_found`, `not_found` |
| `denied`       | The answer that means the connection may not read the document                          |

`fetch` and `list` both carry `tool`, `definition_sha256`, `arguments` and `result`.

| `fetch` key                                                                             | Meaning                                                                                            |
| --------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| `id_path`, `text_path`                                                                  | Required for a JSON result, `text_path` only without `fields`; the id must equal the requested one |
| `title_path`, `link_path`, `revision_path`                                              | Optional paths into a JSON result                                                                  |
| `tags_path`                                                                             | Optional path to the list of the document's tags in a JSON result                                  |
| `access_emails_path`, `access_groups_path`, `access_domains_path`, `access_anyone_path` | Optional paths to the document's access list in a JSON result                                      |
| `text_frame` (`start`, `end`)                                                           | In a `text` result, the document is the text between the two markers                               |
| `title_regex`                                                                           | In a `text` result, a pattern with one group for the title                                         |
| `link_template`                                                                         | A link with `{id}` once, used when no other link is known                                          |
| `truncated_marker`                                                                      | Text that marks a result the server cut short                                                      |

`truncated_marker` is searched in the result's text block as the server wrote it. In a
`structured` result it is searched in the canonical JSON of the structured content:
sorted keys, no space after `:` or `,`, and each string JSON-escaped. A flag is written
`"truncated":true`, and a quote inside a string value `\"`.

| `list` key                                                  | Meaning                                                            |
| ----------------------------------------------------------- | ------------------------------------------------------------------ |
| `items_path`                                                | The list of items in the result; empty when the result is the list |
| `id_path`                                                   | The id inside one item                                             |
| `revision_path`, `modified_path`, `title_path`, `link_path` | Optional paths inside one item                                     |
| `next_cursor_path`                                          | The cursor of the next page; no page follows without one           |
| `complete`                                                  | Whether a listing read to its end names every document             |
| `changed_since`                                             | Whether the tool can list only what changed since a time           |

A result that is itself the list has no place for a cursor, so `load` refuses
`next_cursor_path` beside an empty `items_path`.

An optional path of an item (`revision_path`, `modified_path`, `title_path`,
`link_path`) reads as empty when its last key is absent or `null`. A member above the
last key that is absent, `null` or not an object refuses with `protocol`, and so does a
value that is not a string.

`next_cursor_path` is optional along its whole length. A member that is absent or
`null` at any depth means that no page follows, and so does an empty cursor: a server
may leave out the whole member that holds its cursor on a listing's last page. A member
that is present and is not an object where the path goes on, and a cursor that is not a
string, refuse with `protocol`.

A path is a list of object keys, or under version 2 a JSON path. `not_found` and
`denied` are matchers: `is_error` and `text_prefix`. A result matches when its error
flag equals `is_error` and its one text block starts with `text_prefix`. `load` refuses
a mapping whose two matchers could match the same result, so a denial never reads as a
removal.

## The three rules

**A tool is pinned by digest.** `definition_sha256` is the SHA-256 of the canonical JSON
of `{name, inputSchema, outputSchema, readOnlyHint}` as the server's tool list advertises
them. The reader never interprets the schema, so a tool may use any JSON Schema keyword.
The description is left out: it changes without changing the call.

**Arguments are a template.** `arguments` is a JSON object in which a member
`{"$value": "document_id"}`, `"cursor"`, `"since"` or `"scope"` is replaced by that
value, at any depth. A placeholder with no value drops its key. A fetch names
`document_id` and may name `scope`; a listing may name `cursor`, `since` and `scope`.
Version 2 adds `parent`, the item a listing level lists the items of, `offset`, `page`
and `page_size` for its pagination styles, and `mailbox`, the address the `mailboxes`
call reads the evidence of: that call names `mailbox` and may name `scope`, and no other
call names `mailbox`. A live operation names its parameters as `{"$param": name}`, and a
follow-up may name a value of the fetch or the listing as
`{"$from": {"call": "fetch", "path": "$.id"}}`. Nothing else in a call comes from the
upstream or from the registration.

**A result may be plain text.** `result` is `structured` (the result's structured
content), `json_text` (exactly one text block that parses as JSON) or `text` (exactly
one text block, which is the document). A listing is never `text`. An HTTP request
reads the answer as its own `result` says, `json` or `text` (in the character set the
answer declares). A request that names none reads a `text` call's answer as text and
another's as JSON; a `text` call's request that names `json`, or a `structured` one's
that names `text`, is refused when the mapping loads. A live operation's `result` may
also be `feed`: its one text, read as a `text` call's is, holds an RSS 2.0 or Atom feed
whose entries are the result ([live operations](mcp-source-worker.md#live-operations)).

## Version 2

A version 2 mapping (`"version": 2`) needs a worker of the release that added it: an
earlier worker refuses the file, and a host that holds it stops its run. Every version 1
mapping keeps its digest, and loads unless it is over 65,536 bytes or writes a key
twice ([the complexity budget](#the-complexity-budget)). Version 2 adds these keys:

| Key                                                                                                       | Value                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| --------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `fetch.http`, `list.http`                                                                                 | An HTTP request to the upstream's origin in place of a tool: `method` (`GET`, `HEAD` or `POST`), `path` parts, `query`, `headers`, `body`, `read_post`, `graphql` and `result`. No header names a credential                                                                                                                                                                                                                                                                                                |
| `fetch.modified_path`, `fetch.created_path`, `fetch.author_path`, `list.created_path`, `list.author_path` | The document's dates and author ([dates and authors](#dates-and-authors))                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `fetch.date_format`, `list.date_format`                                                                   | `iso8601` (the default), `epoch_s` or `epoch_ms`                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `fetch.media_type`                                                                                        | `text/plain` (the default), `text/markdown` or `text/html`                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `fetch.follow_ups`                                                                                        | Up to 16 calls made for each fetched document, each one hop from the fetch or the listing                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `fetch.tombstone`, `list.tombstone`                                                                       | An item marked removed: the value at `path` equals one of `equals`                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `fetch.thread`                                                                                            | An issue thread (`shape: issue_thread`) or an email thread (`shape: email_thread`) read as one record the server composes, in place of a text ([an issue thread](#an-issue-thread), [an email thread](#an-email-thread))                                                                                                                                                                                                                                                                                    |
| `list.pagination`                                                                                         | `style` (`cursor`, `offset`, `page_number`, and for an HTTP listing `link_header` or `next_url`), `page_size` (1 to 1,000, 100 by default) and, for `next_url`, `next_url_path`                                                                                                                                                                                                                                                                                                                             |
| `list.levels`                                                                                             | Up to two listing levels below the listing, each naming the `parent` it lists                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `list.expired_cursor`                                                                                     | The answer that says a cursor expired                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `list.lag_s`                                                                                              | How many seconds before the newest time the next listing by time starts: 0 to 3,600, 60 by default ([listing](#listing))                                                                                                                                                                                                                                                                                                                                                                                    |
| `error_states`                                                                                            | Up to 16 answers that end a turn as `needs_reconnect`, `rate_limited` or `upstream_disabled`; only `upstream_disabled` names an `action`, of at most 200 characters                                                                                                                                                                                                                                                                                                                                         |
| `link_pattern`                                                                                            | A link with one `{id}` that names the document a link points at ([ids, links and moves](#ids-links-and-moves))                                                                                                                                                                                                                                                                                                                                                                                              |
| `live_ops`                                                                                                | Up to 32 named reads a live query runs, each with its parameter schema and the parameters of a run that must answer (`golden`)                                                                                                                                                                                                                                                                                                                                                                              |
| `pacing`                                                                                                  | The upstream's own rate: `requests_per_second` and `concurrency`                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `conformance`                                                                                             | The capability words the mapping claims and the recording they are judged on ([qualification](source-contract.md#qualification))                                                                                                                                                                                                                                                                                                                                                                            |
| `fields`                                                                                                  | The field profile each fetched record is read through: `keep` paths and `redact` forms ([field profiles](mcp-source-worker.md#field-profiles))                                                                                                                                                                                                                                                                                                                                                              |
| `api_version`                                                                                             | The upstream API version the mapping was reviewed against (`value`) and where the upstream reports the one it serves ([the API version](#the-api-version))                                                                                                                                                                                                                                                                                                                                                  |
| `mailboxes`                                                                                               | A mail source's mailboxes, 1 to 500 lower-cased addresses, and the one tool call a mailbox (its `mailbox` placeholder the address) whose result names its type, whether it was converted from a user mailbox and what the credential reaches, through `type_path` and `types`, `converted_path` and `converted_from_user`, and `scope_path` and `scopes`, and with `members_path` (and `member_address_path`) its delegates or members ([mail sources](../guides/mail-sources.md#evidence-from-the-worker)) |

### The API version

`api_version` names the upstream API version the mapping was reviewed against, in the
mapping and so in the profile's digest, and where the upstream reports the version it
serves. `value` is letters, digits and `.`, `_`, `:`, `-`, at most 64, the alphabet a
qualification report writes a version in, so the report names the mapping's own. One
place reports it:

- `header`: an answer header, read on every HTTP answer that carries it;
- `path` with `binding` (`list` or `fetch`): a JSON path, read in the first successful
  answer of that call in a turn whose body is JSON, where a missing value reads as none;
  a mapping with no listing reads it in the fetch, and a call whose `result` is `text`
  reports none, so its mapping is refused;
- `server_info`: the version a protocol server names in `serverInfo` when its session
  opens, checked before its tools are listed. A host's channel and a recording report
  none, so a mapping read through them is held to its tool pins alone.

`request_header`, of an HTTP mapping only, sends `value` in that header with every
request; it names no credential header. A binder that reads any other version raises
`api_version_changed`, whose detail is the reported version cut to 64 visible ASCII
characters, `unprintable` for one with any other character, or empty for none: never
more of the upstream's text. The turn ends there, and the engine sends the error with
`observed_api_version` only to a server that lists `api_version_hold`; any other server
is sent `mapping_changed` ([the upstream's API version](../guides/document-worker-as-a-service.md#the-upstreams-api-version)).

A path is a list of object keys, as in version 1, or a JSON path: `$` followed by at
most 16 segments, each `.name`, `['name']`, `[n]` or `[*]`. Filters, recursion (`..`),
slices, unions and scripts are refused, so reading a path evaluates nothing the upstream
wrote. A JSON path reaches nothing through an absent member or `null`, and a member of
another type where the path goes on refuses with `protocol`. `[*]` reads every member of
an array, as `$.labels[*].name` reads the names of an issue's labels as its tags. Only
the paths that read a list may hold it: those of a list of strings, `tags_path`,
`access_emails_path`, `access_groups_path` and `access_domains_path`, and those of an
issue thread's lists, `fetch.thread.labels_path` and the `items_path` of its
`comments` and `events` ([an issue thread](#an-issue-thread)). The budget refuses `[*]`
in every other path, since each reads one value.

The mapped reader runs every key of the format. A host's channel calls tools only, so a
host leaves out a mapping with an HTTP request, with the warning
`mapping <file> is left out: this worker calls tools only`: no claim names its digest,
and its source waits for a service worker that holds it in an `http_mapped` profile, as
one with no worker does. A file the budget or the format refuses stops the host's run,
and the error names the file.

A mapping with `fields` reads each fetched record through its field profile before any
path of the fetch reads it, and a record the profile cannot be applied to refuses with
`profile_refused`, which costs that document and not the turn. `load` refuses a profile
around which the fetch reads: a `text` result, a path of the fetch outside `keep`, and a
redaction at, above or inside a path whose value is read as the upstream holds it: the
`id_path`, the `revision_path`, whose revision would read the same after every edit, so
no edit would be sent, the `modified_path` and `created_path`, and the access paths,
whose list would name `masked` or a bare domain as a reader. The refusal names the
fetch key, as `fetch.modified_path is redacted`. Under a profile `text_path` is optional:
without one the document's text is the profiled record's rendering, one `path: value`
line per kept value, and its media type `text/plain`. A rendering that would write NaN
or an infinity, which a `json_text` result may hold as the token `NaN` or as an
exponent past the float range such as `1e999`, refuses with `protocol`, which costs
that document. The listing gives the document only its id, revision and modified time,
since a listed title, link, author or creation time did not pass the profile. A mapping
without `fields` keeps its digest.
`loom-source-sync spec-check` and `qualify` check the profile as `load` does, and a
refused entry is named `keep[<n>]` or `redact[<n>]`, never by its path. The credential
rules do not read `fields`, in a mapping or a table profile: no request of a mapping
carries its paths, and a table profile's statement carries a kept name only as a column
name, a plain identifier with no space or dash, which can neither hold a scheme and its
token nor start a PEM block. A field named like a credential, which a redaction is for,
is no credential.

A mapping's `conformance` block is qualified by the host backend, over the recording the
block pins, with a reader of the mapping and the credential mode `connected`.
`loom-source-sync qualify --offline --mapping FILE` builds the same subject over the
recording alone, before a host loads the file. A file that loads and holds no
`conformance` block, as every version 1 file does, claims no word: the command exits 0
and prints `spec <digest>  the mapping loads, and holds no conformance block to qualify`
(with `--json`, `{"conformance": null, "spec_digest": "<digest>"}`), and a host loads
the file. A mapping with `fields` prints, after its report, the first record its
recording lists as it would leave the worker: the put's title, link, tags and text, and
what the profile dropped and redacted, or the code that refused it. For a file it cannot
qualify it exits 2 and prints why:

- a line for each key `loom-source-sync spec-check` refuses, which names the file, the
  key's JSON path, the reason and a code
  ([draft and check a spec](../guides/document-worker-as-a-service.md#draft-and-check-a-spec)):
  `budget:<rule>` or `too_large` for the complexity budget, `missing` or `invalid` for
  the format (a key written twice is `$.<key path>: a key written twice (invalid)`),
  and a host's run stops on each of these; `credential_inline` for a credential written
  in the file;
- `a mapping with an HTTP request is qualified through its profile`: a host leaves the
  file out, and `--profile` qualifies the `http_mapped` profile that holds it.

`--live` takes no mapping, since a mapping qualifies live on its host's turn. The golden
run of a live operation fills its parameters into the call's `{"$param": name}`
placeholders, and calls the tool only while the upstream advertises it read-only under
the definition the operation pins: otherwise the `live_ops` word fails
`reader:mapping_changed`. The result is read as `result` says, at `result_path` when the
operation names one (a `text` or `feed` result names none), under the mapping's `limits`
and `denied`, and `result_schema` checks it. In a turn's live stage each run is a step of
the turn's share, as each call of a live reader is. A service runs a mapped profile's
live operations through the profile's own reader class, over its HTTP requests or its
server's tools: on a recorded epoch with no wait, and against the upstream at the pace
of the profile's readers.

## The complexity budget

`mapping_budget.check` holds the file to the budget before the model is built. It runs
the rules in this order and raises `MappingRefused` at the first one the file breaks. Its
message names the rule and the key path and never a value, since a file may hold a token
pasted by mistake.

| Rule              | Refuses                                                                                                                                                                                                                                                                                                                                                                                                                               |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `size`            | A file over 65,536 bytes, in either version                                                                                                                                                                                                                                                                                                                                                                                           |
| `version`         | A version 1 file that holds a key, a JSON path or a placeholder version 2 added                                                                                                                                                                                                                                                                                                                                                       |
| `expressions`     | A path outside the JSON path subset, or a `[*]` in a path that reads one value; template syntax (`{{`, `${`, `#{` or `<%`) in a call; a `$` key that is not a placeholder the call may name; a `link_template` without exactly one `{id}`; a `link_pattern` its rules refuse; a parameter schema other than an object of at most 16 bounded properties, or a result schema with a keyword that evaluates, such as `pattern` or `$ref` |
| `read_only`       | A `POST` without `read_post`, a `graphql` call with no query, or a GraphQL document that defines a `mutation` or a `subscription`                                                                                                                                                                                                                                                                                                     |
| `pinned_tools`    | A tool without `definition_sha256`                                                                                                                                                                                                                                                                                                                                                                                                    |
| `follow_up_count` | More than 16 follow-ups                                                                                                                                                                                                                                                                                                                                                                                                               |
| `follow_up_hops`  | A follow-up whose `$from` names a call other than `fetch` or `listing`                                                                                                                                                                                                                                                                                                                                                                |
| `listing_levels`  | More than three listing levels: the listing and two `levels`                                                                                                                                                                                                                                                                                                                                                                          |

A version 1 file is held only to `size`, `version` and unique keys, and the rules after
`version` hold a version 2 file only. A key written twice is refused right after `size`,
as `a key written twice at <key path>`, such as `a key written twice at fetch.arguments.q`.
Under `fields` the key path stops at the object that holds the key, `fields.keep`,
`fields.redact` or `fields`, since a key there is a path of the upstream record; a table
profile's `fields` is named the same way, and so is a key beside `keep` and `redact`,
refused at `fields` as `a field profile holds only keep and redact`.
The GraphQL rule reads the keyword of each operation the document defines at its top
level, after it drops strings, block strings and comments, a comment ending at a line
feed or a carriage return: `query { items(filter: "mutation") { id } }` is a read. This
listing is refused:

```json
"list": {
  "http": {
    "method": "POST",
    "path": ["graphql"],
    "read_post": true,
    "graphql": true,
    "body": { "query": "mutation { delete(id: 1) { ok } }" }
  }
}
```

with `mapping refused by the read_only rule at list.http.body.query`. Each rule refuses
a file like these, which is otherwise a valid version 2 mapping, with the text beside it:

| Rule              | The file holds                                                                                                                             | Refusal                                                                                  |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------- |
| `size`            | 66,560 bytes                                                                                                                               | `mapping refused by the size rule at $`                                                  |
| `version`         | `"version": 1` and `"list": {"created_path": ["created"], ...}`                                                                            | `mapping refused by the version rule at list.created_path`                               |
| `expressions`     | `"list": {"id_path": "$..id", ...}`                                                                                                        | `mapping refused by the expressions rule at list.id_path`                                |
| `expressions`     | `"list": {"id_path": "$.ids[*]", ...}`                                                                                                     | `mapping refused by the expressions rule at list.id_path`                                |
| `expressions`     | `"fetch": {"arguments": {"q": "{{doc}}"}, ...}`                                                                                            | `mapping refused by the expressions rule at fetch.arguments.q`                           |
| `read_only`       | `"list": {"http": {"method": "POST", "path": ["graphql"], ...}}` with no `read_post`                                                       | `mapping refused by the read_only rule at list.http.method`                              |
| `pinned_tools`    | `"fetch": {"follow_ups": [{"name": "comments", "call": {"tool": "get-comments", "arguments": {"page": {"$value": "document_id"}}}}], ...}` | `mapping refused by the pinned_tools rule at fetch.follow_ups[0].call.definition_sha256` |
| `follow_up_count` | 17 entries in `fetch.follow_ups`                                                                                                           | `mapping refused by the follow_up_count rule at fetch.follow_ups`                        |
| `follow_up_hops`  | a second follow-up whose argument `page` is `{"$from": {"call": "first", "path": "$.id"}}`, where `first` is the first follow-up           | `mapping refused by the follow_up_hops rule at fetch.follow_ups[1].call.arguments.page`  |
| `listing_levels`  | three entries in `list.levels`                                                                                                             | `mapping refused by the listing_levels rule at list.levels`                              |

## Ids, links and moves

A document's id is the id the mapping reads, scoped by its source: the same id under two
sources names two documents, each at its own address. Under version 2, when the listing
maps `link_path`, a listed revision carries the item's link as
`<revision>~<the first 16 hex digits of the link's SHA-256>`, and the fetched document's
revision is folded the same way, so the listing and the fetch name one revision. A link
that moved while nothing else changed is then a new revision at the same address: `put`
finds the copy's title, text and tags unchanged and writes its document row alone, with
the new link, and embeds nothing
([what a turn uploads](document-sources.md#a-worker-subjects-turn)). A link off
`link_origins` is no link and moves nothing. A revision that would pass 2,048 bytes with
the link is replaced by its own SHA-256 first. A version 1 mapping's revisions carry no
link.

`link_pattern` is the reverse of `link_template`: a link with one `{id}` that names the
document a link points at. Its rules, in order: at most 512 characters (`size`); an
`http://` or `https://` scheme (`scheme`); exactly one `{id}`, outside the host and its
port, which it may follow directly (`id`); a host and no user name (`host`); no other
brace (`brace`); no `#` (`fragment`). A link names an id when its scheme and host match
in any case and the rest starts with what the pattern holds before `{id}` and ends with
what it holds after. The link's fragment is dropped, and so is its query when the
pattern has no `?`. When `{id}` follows the host directly, the id is the link's path and
query. `source_worker/tests/fixtures/link_pattern_cases.json` holds the cases every copy
of these rules is held to, the worker's and the server's. The harness checks a declared
pattern on the spec's recorded fixtures, and the server resolves a link through it only
once that check passed under the assigned digest
([the link pattern](source-contract.md#the-link-pattern)). A reader profile declares one
in the same key.

## Dates and authors

A document carries its modified time, its creation time and its author apart: no date
fills another, and an absent one stays empty. Under version 2 the fetch reads
`modified_path`, `created_path` and `author_path` first and falls back on the listing's
values. `date_format` says how a date is written: an `iso8601` date is kept as sent and
must carry an offset; `epoch_s` and `epoch_ms` take a whole number, or a string of
digits, and read as ISO 8601 in UTC with `Z`. An absent value, `null`, `""`, `0` and the
epoch instant are no date. A fetched value that is not a date refuses the document with
`protocol`, and a listed modified time that is not one fails the listing, since `since`
is read from it. A listed creation time or author that does not read is empty, since
neither drives the walk, and the fetch's own value stands.

A `put` carries the creation time as `created_at` and the author as `source_author`,
and only to a server whose claim answer lists `put_dates` in `server_features`. The
server stores them in the copy's metadata as `source_created_at` and `source_author`
([what a turn uploads](document-sources.md#a-worker-subjects-turn)). A server whose
claim answer lists no `put_dates` is sent neither; a put such a server serves anyway
names both in `ignored_args`, and the copy gets them at the document's next revision,
since the worker puts nothing for an unchanged document.

## Listing

`list_since(checkpoint, full)` yields pages until the cursor runs out or
`max_pages_per_turn` pages were read. A page's `more` is true while a cursor is pending,
so the last page of a call that stopped at that bound says that more is left. The scope
is the registration's one item, sent through the `scope` placeholder, so one mapping
serves every container of a server. Without `list`, the reader yields the registration's
items as one page that is not complete.

Each page carries a checkpoint: JSON of at most 4,096 bytes that holds the pending
cursor and the listing's times, and no document text. A later call with that checkpoint
resumes the listing at its cursor. Its pages name only the rest of the listing, so its
last page is not `complete`. A cursor too long for the checkpoint refuses with
`protocol`.

When a listing ends and the mapping sets `changed_since`, the checkpoint's `since` is
the newest modified time the listing saw, less the listing's `lag_s` (60 seconds unless
a version 2 mapping sets it): an upstream may list a change a little after the time it
stamps on it. `since` is never later than the time the listing started, less `lag_s`.
The reader reads the wall clock when a listing starts without a cursor and carries that
time in the checkpoint while a cursor is pending. The cap covers two cases:

- A document that is edited after its page was listed, while the listing still runs or
  waits for its next turn. Its new time is after the listing's start, so the next
  listing by time names it.
- An item stamped in the future. It would otherwise move `since` past every later edit.

A newest modified time with no `lag_s` before it, such as a zero time sent for a time
that is not set, refuses with `protocol`. Under version 2 a listed time is read in the
listing's `date_format`, and the epoch instant is no time.

A call with `full` false sends `since` through the `since` placeholder, written in the
listing's `date_format`: a string in ISO 8601 in UTC to the second, or the epoch seconds
or milliseconds as a JSON number. The checkpoint keeps it in ISO 8601. A listing
filtered by time is never `complete`. A call with `full` true lists without the filter
and restarts a filtered listing that was pending.

### Page size

A listing or a level whose call names `page_size` asks a failing page again smaller, as
the claim's `page_size_floor` and `page_retries` say (the `knowledge_page_size_floor`
and `knowledge_page_retries` settings). A page that answers `timeout`,
`upstream_unavailable` or `too_large` is asked again after a pause of 1 second, doubling
up to 16, at half the size before and never below the floor, and the level's later pages
of the turn are asked at the size that answered. A page still failing after the retries,
or whose next try would start at or past the step's deadline, ends the listing with its
last error. Any other code ends it at once, the upstream's rate limit (`rate_limited`)
included, and so does a retry the pace would start only past the step's deadline: it is
not sent, as any call the pace cuts (`sync_types.StepSpent`). Each call after a page's
first waits for the turn's share, which never refuses one: at the turn's deadline it
ends the turn with its listing `partial`, and a turn that moved nothing on ends
`timeout` when the share's rate alone left the page too little time
([transports and deadlines](#transports-and-deadlines)). The page counts once against
`max_pages_per_turn`. A claim without the two fields asks no failing page again.

A position holds at any size: an offset or a cursor is sent as it was, with the smaller
size. A page number names a page of the size asked, so a page number listing reads a
page asked smaller whole, in parts: each part is the page at the smaller size that holds
the next item, less the items before it and past the page's end. The parts count as the
one page and share its retries and pauses, and the checkpoint after it names the next
page at the declared size, so each page read moves the listing on. A `Link` header or a
`next_url` names its own size: the first page is asked again smaller, and a later one
again at its link. The step is the worker's copy of the server's own
(`server/clients/page_step.py`), and `tests/unit/test_page_step_copies.py` holds the two
to the same sizes and pauses.

## Fetch

In a JSON result the id is read at `id_path` and must equal the requested id. In a
`text` result the id is the requested one. The other values fall back in order:

| Value    | Order                                                                                   |
| -------- | --------------------------------------------------------------------------------------- |
| Title    | `title_path`, or `title_regex` on the first 4,096 bytes; the listing; the id            |
| Link     | `link_path`; the listing; `link_template`                                               |
| Revision | `revision_path`; the listing; the SHA-256 of the text                                   |
| Modified | `modified_path` (version 2); the listing                                                |
| Created  | `created_path` (version 2); the listing's `created_path`                                |
| Author   | `author_path` (version 2); the listing's `author_path`                                  |
| Tags     | `tags_path`                                                                             |
| Access   | `access_emails_path`, `access_groups_path`, `access_domains_path`, `access_anyone_path` |

A link that is not `https`, or whose origin is not in `link_origins`, is dropped: the
document has an empty link.

`tags_path` names a list of strings, such as an issue's labels. The document carries
them in the list's order as its tags. A path that is absent at any depth, and a value
that is not a list of strings, give the document no tags and refuse nothing. The reader
does not filter the list: [`put`](document-sources.md#a-worker-subjects-turn) refuses
the document for more than 32 tags, a tag that is empty or over 64 characters, and a
tag that starts with `source:`, `source-id:` or `source-kind:`.

The four access paths read who may open the document upstream: the addresses, the
upstream's group names and the mail domains, each a list of strings, and a boolean for
every signed-in reader. A mapping that names one of them gives each document an access
list, with the time of the fetch that read it as its `checked_at`; a path it leaves out
reads as an empty list, or as `false` for `access_anyone_path`. Unlike `tags_path`, a
named path is required: a value that is absent at any depth, `null`, or of another type
fails the document with `protocol`, so no document is read without its list. The reader
cuts no list: `put` answers `access_missing` with `reason: too_many_entries` for one
past the server's bound. A `text` result names no access path.

```json
"fetch": {
  "tool": "get-page",
  "definition_sha256": "<sha256>",
  "arguments": { "id": { "$value": "document_id" } },
  "result": "structured",
  "id_path": ["id"],
  "text_path": ["body"],
  "access_emails_path": ["sharing", "people"],
  "access_groups_path": ["sharing", "teams"],
  "access_anyone_path": ["sharing", "public"]
}
```

What the engine does with the list is in [access lists](#access-lists).

With `fetch.media_type: text/html` the fetched text is HTML: the document's text is its
[conversion](#html-conversion) and its media type `text/markdown`, and a title the fetch
did not give is the page's `<title>`.

### An issue thread

A fetch with a `thread` block (`mapping.Thread`) reads its result as an issue thread:
the head fields, the author, the comments and the field changes, each through a JSON
path of the block, a follow-up's result included (`$.follow_ups.<name>`), into one
record (`mapping_read.thread_record`). The document's text is the record's JSON with its
keys sorted (`issue_thread.text_of`), sent as `application/vnd.loom.issue-thread+json`,
and the server composes it as a native tracker's issue. The worker composes nothing, so
the copy never depends on its release. Such a fetch names no `text_path` and no field
profile, and reads a JSON result. Its title is the fetch's `title_path` alone, or empty
for the server's title from the record; its link, revision, dates, author, tags and
access read as for any fetch.

A change to a field `event_fields` does not name is dropped before any other value of it
is read. Every time is written in UTC, an issue without its own opening opens at the
document's creation time, else its modified time, and a link off `link_origins`, or one
the put's link rule refuses (`issue_thread.record_link`), is written empty, so no link
refuses the issue at the server. A title, an opening, a comment's time, a change's field
or a kept change's time that is missing raises `shape_record_incomplete`. The number, a
change's field, values and id take a number or a boolean as its JSON text, and any other
value of another type than its path reads raises `protocol`. Only `labels_path` and the
two `items_path` read through `[*]` ([version 2](#version-2)). The keys and the record's
format are in the [guide](../guides/document-worker-as-a-service.md#shapes).

### An email thread

A `thread` block of `shape: email_thread` (`mapping.EmailThread`) reads its result as an
email thread of a mail source: the mailbox, named or read through `mailbox_path`, the
conversation id and each message of the `messages` list, through the paths of its
block, into one record (`mapping_read.email_thread_record`) under the media type
`application/vnd.loom.email-thread+json`, which the server composes with the mail
composer. The document names the mailbox (`SyncDocument.mailbox`): the engine sends no
thread from a mailbox its claim withholds. Of each message's headers only those that
mark automated mail are kept. A thread with no mailbox or no message, or a message
without its id or time, raises `shape_record_incomplete`. Only `references_path` and
each list's `items_path` read through `[*]`. The record's format is in the
[guide](../guides/document-worker-as-a-service.md#an-email-threads-record).

## HTML conversion

`to_markdown` turns an HTML page into Markdown text, for the sitemap reader's pages, a
mapping's `text/html` fetch, a table's `html` rows and the HTML text of a `feed` live
operation's entries. It reads the page in one pass with the standard library's parser,
and the bounds below keep the text within a small multiple of the page's size.

- **Region.** The text is that of the page's `<main>` elements, of its `<article>`
  elements when it has no `<main>`, and of its body otherwise. A region may open inside
  a table, as on a page laid out in table cells (see the layout tables below). As in a
  browser, the end tag of a region that opened outside a table closes nothing inside
  that table, a layout table included, and the end of the layout table cell a region
  opened in closes the region: its `</td>` or `</th>`, the next cell or row of that
  table, or the table's end.
- **Left out.** Scripts, styles, navigation, page headers and footers, asides, forms,
  images, `<svg>` and `<canvas>` drawings, and `<iframe>`, `<video>`, `<audio>`,
  `<object>` and `<embed>` elements leave no text, nor does an address a link points to.
- **Headings and lists.** A heading keeps its level. A list inside a list is indented
  two spaces a level, eight levels at most, and an ordered list's items keep their
  numbers.
- **Code blocks.** A `<pre>` is a fenced block as written, inside a fence longer than any
  run of backticks in it. A `language-<name>` class of the `<pre>` or of its `<code>`,
  whose name matches `[A-Za-z0-9_+-]{1,32}`, is the fence's info string.
- **Tables.** A table is a GFM table: its first row is the header, then a `| --- |`
  row. The header is as wide as the widest row; a shorter row is not filled, as GFM
  reads its missing cells as empty. A row whose cells are all empty is left out, and a
  `|` in a cell is written `\|`. A GFM cell is one line, so inside it a paragraph, a
  line break, a list and a heading read as a space, and a table inside a cell reads as
  its text. What a table holds in no row, as after a table the page never closes, is
  read as outside a table and comes before the table's rows, where a browser shows it.
- **Layout tables.** A `<pre>` inside a table row, and a `<main>` or `<article>`
  anywhere inside a table, make the table the page's layout rather than its data: a
  highlighter's line-numbered code and a page laid out in table cells are such tables.
  Each row read before that element is a line of its cells' texts, and from there on
  the table is read as outside a table: each `<pre>` is a fenced block with its
  language, and each cell's text is apart from the one before it. A `<pre>` that opens
  in a row and holds two or more lines of one number each, each one more than the line
  before, is the line numbers a highlighter writes beside its code when the next `<pre>`
  follows it in that row with nothing read between: it then leaves no text and is not
  counted. One number alone, or such a column with no code block after it in its row,
  stays a code block.

`Converted.dropped` counts what the text left out, by kind: each element the second item
above names, by its tag (`img`, `script`, `svg` and the rest), and each table inside a
table cell that reads as the cell's text as `table_in_cell`. An element inside one
already left out is not counted, nor is one in the page's head or outside the region the
text is taken from, so a site's navigation around a page's `<main>` counts nothing. The reader gives the counts to the
engine as `SyncDocument.dropped`, and each commit carries the turn's total
([the engine's turn](#the-engines-turn)).

The kinds are `DROPPED_KINDS`, a set the commit op holds too, and the server refuses a
commit that names a kind outside its set. A new kind therefore joins the server's set a
release before the converter counts it, and leaves it a release after the converter
stops counting it, so no server of a rolling upgrade refuses a worker's commits.

## Removal

`removed` answers `gone`, `present` or `unknown`, and raises `rate_limited` and nothing
else: the upstream's rate limit ends the turn as at any call. It fetches the id under
`fetch_not_found`, and under any mode once the fetch declares a `tombstone`: the
`not_found` answer is `gone`, a readable document is `present`, and a denial, a timeout,
any other error and an unreadable result are `unknown`. Under the modes `listing` and
`none` with no fetch `tombstone` it makes no call and answers `unknown`. An id this
reader already read with a tombstone is `gone`, with no call (below).

`gone` also needs evidence that the scope still reads, taken after the not-found answer.
A server may answer for what a connection can no longer see as for what is not there,
and a connection may lose the scope in the middle of a turn. The reader reads again what
the scope already gave it:

- When its listing named an item, it calls the listing again, without a cursor or a
  time, and the first page must name an item.
- Otherwise, or when that fails, it fetches the document it read last, through `fetch`
  or a `present` answer, and that document must still read. When that is the document
  asked about, the answer is `unknown`: the reader tries no earlier document.

A reader that has neither listed an item nor read a document answers `unknown`, and so
does one whose evidence no longer reads. A `gone` answer to the not-found answer takes
at least one call after the fetch.

A version 2 mapping may also declare a `tombstone`. A listed item its listing's
`tombstone` marks removed is not fetched, and the page reports its id `gone`. A fetch
whose result its fetch's `tombstone` marks is `not_found`. `removed` answers `gone` for
an id this reader read either way, with no call, and for an id whose own fetch reads
the tombstone, with no evidence call: the record itself says it was removed.

A version 2 mapping's removals are evidence only once the
[conformance harness](source-contract.md) proved them for its spec, so the reader says
`removal_needs_proof` (`sync_types.RemovalNeedsProof`). The turn acts on its `gone`
answers, a page's and `removed`'s, only when the claim's `proven` names
`removal_evidence`, and retires a copy a complete listing leaves unnamed only when it
names `complete_enumeration` ([the engine's turn](#the-engines-turn)). Until then a
tombstoned item is skipped and a tombstoned fetch costs its document, and neither
retires anything. A turn that qualifies the spec itself acts on a word only when its own
report proves it too, so a word that qualification fails retires nothing in that turn.

Until `complete_enumeration` is proven its absence check runs as for a reader that sets
`absence_retires` false: the last commit of a listing read whole says `absence_checked`
only when the listing named every copy, so a changed field profile's mark stays while a
copy is left unnamed, and carries `absence_retires: false`, which clears a retirement
the share guard held for the source.

## Transports and deadlines

`MappedReader` walks the mapping, and a `Binder` sends each call. Every call of one
mapping goes by one transport (`mapping_read.transport`). No reader runs a mapping that
mixes them: `spec-check` and `qualify` refuse one at `$`, a mapped profile that holds
one is refused, and a host leaves one out.

- **Tools.** `McpBinder` calls each tool through a `ToolCaller`: an account host's
  channel ([the host backend](mcp-source-worker-boundary.md#the-host-backend)), or, in
  a service worker, a minimal protocol session with the server at the `path` of the
  profile's origin (`McpSite`, the reader `mcp_mapped`). Before its first call of a turn
  the reader lists the tools once, and a tool that any call of the mapping names (each
  listing level, the fetch, each follow-up, each live operation) and that is missing,
  not advertised read-only or advertised under another definition refuses the turn with
  `mapping_changed`. A refusal of the listing for a code that would cost one document is
  `upstream_unavailable`: the listing reads no document. The session opens with
  `initialize`, reads a JSON answer or an event stream, and imports no protocol SDK. A
  message of the stream that names a `method` is the server's own request or notice and
  answers no request, whatever its id. An answer of the endpoint that is no success
  ends the turn: a `401` is `reconnect_required`, a rate limit `rate_limited`, and any
  other status, a redirect included, `upstream_unavailable`.
- **HTTP.** `HttpBinder` sends the request each call pins to the profile's origin
  (`HttpSite`, the reader `http_mapped`): its method, its path parts each encoded as one
  segment, its query (a key whose value is absent is left out), its fixed headers and
  its body, with only the mapping's placeholders filled. A `POST` goes only where the
  call is `read_post`. A next page the upstream names, in a `Link` header or at
  `next_url_path`, is resolved against the page that named it and asked only on the
  same origin; another is `protocol`. The request carries the profile's credential as a
  bearer token, follows no redirect, reads no proxy setting and goes to the one public
  address the origin's name resolved to. The worker sets `host`, `user-agent`,
  `accept-encoding`, the bearer token and a body's `content-type` itself, over a header
  of the mapping with the same name in any case.

A mapped profile is `{"reader": "http_mapped" | "mcp_mapped", "origin": ..., "mapping":
{...}}`, with `credential_file` when the upstream needs one and, for `mcp_mapped`, the
server's `path`. The origin is `https`, and the mapping is held in the profile, so its
digest covers the mapping. The profile claims its words in its own `conformance` key
beside `mapping`, which is the block a service qualifies: a `conformance` block inside
the mapping is refused. The profile takes no other key.

**Deadlines.** Every call ends by its own deadline, never past the step's: in a service
worker `call_timeout_seconds` (30 by default) after it starts, and beside a host
`HostLimits.call_timeout_s` (30 seconds by default). Beside a host the tool listing runs
inside the turn's first call, under that call's deadline, or ahead of a listing page
that sends its page size, under a deadline of its own. A service's protocol session
gives each of its requests that deadline instead, the requests that open it and list its
tools included, and none of them past the step's. Over HTTP the deadline covers the
connection, the answer's headers and every piece of its body. A call cut by it raises
`timeout`.

**Classes.** Every answer is checked against `error_states` first, in order: the first
whose matcher the answer meets ends the turn in its state (`needs_reconnect` as
`reconnect_required`, `rate_limited`, `upstream_disabled`), ahead of any class the
transport gives it. Over HTTP the error flag is a status of 400 or more and the one text
is the body: a success that a `text` call reads, decoded in the character set its
`Content-Type` declares (UTF-8, US-ASCII, ISO-8859-1 or Windows-1252, any other being
`protocol`), and any other answer decoded as UTF-8, bytes that do not decode replaced.
Then a listing's `expired_cursor`, which starts the listing over once (a
second expiry in one call is `protocol`); then `denied`; then the transport's own class:
an error tool result is `protocol`, and an HTTP answer reads as the table says.

| Status                         | Code                   | Costs                    |
| ------------------------------ | ---------------------- | ------------------------ |
| 401                            | `reconnect_required`   | the turn                 |
| 403                            | `denied`               | the document             |
| 404, 410                       | `not_found`            | the document; no removal |
| 429, or 503 with `Retry-After` | `rate_limited`         | the turn                 |
| 500 and above                  | `upstream_unavailable` | the document at a fetch  |
| any other, a redirect included | `protocol`             | the document             |

On a page of the listing, which reads no single document, a code that costs the
document ends the turn `protocol`. An `upstream_unavailable` or `timeout` fetch costs its
document, and three in a row end the turn ([what is counted](#the-engines-turn)); at a
listing either ends the turn.

A rate limit carries the answer's status and rate-limit headers alone to the server.

**Budget and pacing.** A step of the turn (a listing page, a fetch) may make more than
one call: the pages of the levels above the documents', a restart after an expired
cursor, a listing page asked again smaller or read in parts ([page size](#page-size)),
and the follow-ups of a fetch. A removal check is no step of the turn.

- **The share.** The turn's share of the upstream budget allows the step's first call.
  The reader awaits the share before each call after it, and before every call of a
  removal check, its first included (`sync_types.CallsPerStep`), so every call is one
  step of the share and a check that calls nothing spends none.
- **The pace.** The mapping's `pacing` spaces the calls at the upstream's own rate as
  well, with at most its `concurrency` in flight at once. A call's own deadline starts
  once its wait is over.
- **A call the pace cuts.** A call whose wait would reach the step's deadline is not
  sent. The step ends at once, and the turn reads it as its time spent, as when its
  share has no step left (`sync_types.StepSpent`). The next turn lists the page that
  was cut again from its start. The conformance harness reads `StepSpent` as its
  deadline, so a live check or live operation it stops fails `deadline`, in a turn and
  in `qualify --live` alike.
- **Moving on.** A turn moved its source on once it committed a page, or once the server
  stored one of its puts or answered `unchanged` for a copy the source held: the next
  turn finds that copy current and does not fetch it again. An `unchanged` answer for a
  document with no copy stored nothing, as for a document the server keeps out. An
  upload a batch carries counts once the batch is answered: a turn the pace cut sends
  the batch of the page that was cut first, and is judged after it.
- **Resting a profile.** A turn the pace cut leaves its profile out of the claims
  (`sync.Resting`) in two cases. When it moved nothing on, the next turn sends the same
  calls before the one that was not sent, so a turn claimed before the pace lets that
  call start would spend the wait out of time it needs. When the wait would leave a
  turn claimed then less than the call's timeout, that turn would cut the call short.
- **`paced_until`.** In both cases the report names the profile with the time the pace
  lets the call start (`TurnReport.paced_until`). The service loop and a host's run
  leave the profile out of their claims until then and claim the worker's other
  profiles meanwhile. A claim names profiles, not connections, so beside a host a
  mapping left out is left out on each of its connections. A host's run ends once every
  profile is left out. After any other cut the profile stays in the claims, and its
  next turn waits for the pace and reads on.
- **Ending `timeout`.** A turn that moved nothing on ends `timeout` in two cases, and
  the source backs off with that error rather than listing the same page at every
  interval. The share ran out while the reader waited to send a call inside a step, as
  between the parts of a page read smaller ([page size](#page-size)), and the share's
  rate alone would have cut it: one interval of that rate for each step since the
  listing's first (`budget.Pacer.spaced_s`) starts the call it cut at or past the turn's
  length, so the next turn stops at the same call. Or the pace alone would have cut it:
  one interval for each of its own calls since the listing's first (`sync_types.Paced`)
  starts the call it cut at or past the turn's length, so no turn reads further at that
  pace. Each case counts its own intervals alone: what else held its calls back (a
  qualification, a pause or a share of 0 the server answered, the other case's waits,
  a slow answer, the calls of another turn of the profile) does not count, as a turn it
  does not hold reads on.
- **The session's own requests.** Beside a host the tool listing shares the slot of the
  turn's first call, unless that call is a listing page that sends its page size: the
  listing then runs before the page's slot, under a call's timeout. A service's protocol
  session sends requests of its own beside the calls, so it spaces each of its requests
  by the pacing in the reader's place. The requests that open the session and list its
  tools keep that rate too: each waits for its start before its deadline starts, and one
  whose wait would reach the step's deadline is not sent.
- **Where the pace is kept.** The pace holds per profile in a service, and per
  connection and mapping beside a host, not per reader. A service's reader class, and
  beside a host each connection under each mapping, holds one spacing for every reader
  it builds. The readers of a turn, its live checks and live operations included, the
  turns a service runs at once (`turn_concurrency`) and the next turn of one worker
  keep it: each call reserves its start before it waits, so two turns never start
  calls closer than the pace allows. Each reader counts its own turn's calls alone
  (`Spacing.share`). Beside a host the next run keeps the pace too, through the
  `HostState` the job keeps and gives each run, which drops the pace of a connection
  the host no longer allows or a mapping it no longer holds. Two profiles or two
  mappings of one upstream, and two workers, each keep their own pace.
- **A replay.** A replay of a recording waits for no pace: its reader class is built
  with `paced` false. A replayed mapped reader reads its clock at the recording's time,
  in a service as beside a host. A tool recording holds the tool calls rather than a
  session's HTTP exchanges, so a service replays an `mcp_mapped` profile's recording
  through its mapping over the recorded tools, as a host's qualification does, with no
  session and no reader class.

**Listing.** A listing with `levels` lists the scope's items, then each item's items
under the `parent` placeholder, down to the documents. Its checkpoint's cursor holds,
for each level, the page, the index of the item listed now and a short digest of that
item's id, then the documents' next page, so a walk cut by the calls one turn may make
goes on at the next turn, which reads the levels above again without counting them. An
item is found where its page lists it now, so an item added or removed before it moves
the walk with it. When the page no longer lists the item, the walk goes on with the item
at its index, from that item's first page. A level pages as its `pagination` says: by
cursor, by `offset` from 0 or `page` from 1 (an empty page ends the level, and so does a
short one when the call names `page_size`), or by the next page a `Link` header or
`next_url_path` names, which only an HTTP listing has: `load` refuses a listing or a
level that calls a tool and pages by either.

## Failure codes

`ReaderError` carries one code and no upstream text.

| Code                      | Raised by the reader when                                                             |
| ------------------------- | ------------------------------------------------------------------------------------- |
| `mapping_changed`         | A mapped tool is missing, not read-only or differs from its pinned digest             |
| `too_large`               | A result or text is over its bound, or holds the truncation marker                    |
| `denied`                  | A result matches `denied`, or an HTTP answer is 403                                   |
| `not_found`               | An HTTP answer is 404 or 410, or a fetch's `tombstone` marks the result               |
| `upstream_disabled`       | An answer matches an `upstream_disabled` error state                                  |
| `api_version_changed`     | The upstream reports another API version than `api_version.value`                     |
| `protocol`                | Any other error result, a not-found answer to `fetch`, or an unreadable result        |
| `shape_record_incomplete` | An issue thread's record lacks a value it needs ([an issue thread](#an-issue-thread)) |
| `timeout`                 | A call did not answer by its deadline                                                 |

A code raised by a follow-up call of a fetch is marked `follow_up`: it says nothing of
the document itself, so the turn counts the document `follow_up_failed` and takes it as
no denial and no removal.

A `ToolCaller` raises the same error for its own failures, with one of the remaining
codes: `reconnect_required`, `access_revoked`, `tool_not_allowed`, `server_off`,
`rate_limited` or `upstream_unavailable`. A caller over an account host's channel also
raises `timeout` for a call the channel timed out and `too_large` for a result the
channel refused for its size
([the host backend](mcp-source-worker-boundary.md#the-host-backend)).

## The sitemap reader

`SitemapReader` reads a public documentation site: the listing is the site's sitemap, a
document is one HTML page or its Markdown source, and the reach is one `https` origin.
It needs no mapping and no `ToolCaller`. `SitemapSite` is its reader class in the
service worker's `READERS`, under the name `sitemap`: it admits a profile and answers a
new `SitemapReader` for each turn. The profile's keys, the network rules and what the
reader does not read are in the
[guide](../guides/document-worker-as-a-service.md#a-public-documentation-site-from-its-sitemap).

**Listing.** `list_since` reads `/robots.txt` and the sitemap, follows a sitemap index
one level, and yields a `Page` for each sitemap file and for each 100 entries of one.
An item is a `<loc>` on the profile's origin that the profile's prefixes and
`robots.txt` leave to the reader: its id is the URL's path and query, its revision the
`<lastmod>`, and its modified time that `<lastmod>` with an offset. Every call lists the
whole sitemap, so `full` changes nothing, and a source of this reader is assigned with
`changed_since` left false. One call reads 50 sitemap files at most and leaves `more`
true on its last page when files are left, so an index of more files is never
`complete`. A sitemap file is a path `robots.txt` must leave to the reader, as a page
is: a disallowed sitemap path raises `protocol` before a request, and a disallowed
file of an index is left unread, as one on another origin is.

The checkpoint is three numbers: the sitemap file, the entry in it and the pages listed
so far. A call that goes on from one reads no file before it, counts `max_pages` from
the number it holds, and is never `complete`. A checkpoint the reader did not write
starts the listing over.

The last page is `complete` when one call read every file from the first, each file
answered 200, parsed to its end, stayed under the reader's bounds and named a page, no
file was left unread, and the listing named fewer than `max_pages` pages. A `gone` list
is always empty.

**Fetch.** With `markdown_alternate`, the page's Markdown source first: one GET with a
Markdown `Accept`, of the page's path with `root_document` or `suffix` added. A 200 in
a Markdown media type within `max_page_bytes` is the document, its text as sent and its
title the first level-one heading outside a fence; every other answer that does not end
the turn, a 500, a redirect and a compressed answer included, leaves the page to be
read. In `llms_txt` mode the index is read once a turn, for the sources it links on the
origin: a page whose source in its own form the index does not link, but whose source
in the other form it does (`<page>/<root_document>` for a page that does not end in
`/`, `<page><suffix>` without the closing `/` for one that does), reads that one. No
page is listed from the index, and an index that is not found or fails, a 5xx included,
links nothing. Then one GET of the page. With `follow_redirects: same_origin`, a 301,
302, 303, 307 or 308 whose `Location` resolves to a path of the origin that the
profile's prefixes and `robots.txt` admit is read as a listed page is, its Markdown
source first, at the same pinned address; the document's id and link are that path. The
reader is then a `FollowsMoves`: `follows_moves` answers true, and `moved_to` answers
the path a page's followed redirect named, also when the page failed there, unless
that path answered 404 or 410 or redirected again. `locate` follows a page's redirect
the same way from the page's own answers alone: one GET that reads no body, one more
at the path a redirect names, and no Markdown source. A redirect
to another origin, to a path not admitted, or to a second redirect refuses with
`protocol`, as does every redirect under `never`. A status other
than 200, a 500 included, a body that is not `text/html` and a `Content-Type` character
set other than UTF-8, US-ASCII, ISO-8859-1 or Windows-1252 refuse with `protocol`; a
body over `max_page_bytes` refuses with `too_large`. `to_markdown` gives the title, the
text and the elements it left out ([HTML conversion](#html-conversion)). With
`drop_leading_blockquote_prefix`, a quoted block at the top of a Markdown source, after
blank lines and one level-one heading, whose first line starts with the prefix is
removed with the blank lines after it, before the revision is taken. The conversion
writes no `>` for a quote, so the rule never reads a page's HTML, and `_Config` refuses
the prefix without `markdown_alternate`. The revision is the listed `<lastmod>`, and the
SHA-256 of the text when the listing gave none. The document's media type is
`text/markdown`. Its tags are `path:<segment>` for each of the first `path_tag_segments`
segments of its path, in lower case, without a segment whose tag would be over 64
characters: none at the profile's default of 0.

**Report.** `options` answers the profile's options a person reads on the source, the
prefix lists and the note's text left out, and `counters` the turn's counts above 0:
Markdown sources read and fallen back from, index links to another origin and an
index not read, redirects followed and refused by cause, pages `locate` was asked
about and leading notes removed. A reader with both
methods is a `ReportsOptions`, and the engine sends what they answer with the turn's
last commit.

**Removal.** `removed` answers `gone` for a page that answers 404 or 410, when this
reader's listing read the sitemap before that answer and the sitemap answers again
after it. A reader that listed nothing, any other status and every failure but a rate
limit answer `unknown`, and a 200 answers `present`. A rate limit of the page or of the
sitemap raises `rate_limited`, which ends the turn as at any step.

**Failures.** A 429, or a 503 with `Retry-After`, raises `rate_limited`. Any other 5xx
but a page's or a Markdown source's 500 and any of the index's, a connection that fails,
a name that resolves to no public address and a sitemap path that serves no sitemap
raise `upstream_unavailable`. A page's 500
is that page's failure: `fetch` raises `protocol`, which the engine counts against the
page, so a page that fails on every turn does not hold the pages after it. A sitemap
with a document type declaration or an entity declaration, and a `robots.txt` that
redirects or is over its bound, raise `protocol`.

**Construction.** `SitemapSite(profile)` is what the worker calls, and it is called with
nothing else: requests go through a transport that reads no proxy setting, the name is
resolved by `resolve_public_address`, which answers only when every address of the name
is public, and the delay is the event loop's sleep. The keyword arguments `transport`,
`resolve`, `sleep` and `files_per_call` replace those for a test, and a replay passes
`paced` false, which waits for no delay. No profile key, setting or environment variable
reaches them, and the reader checks the resolved address itself, so a resolver that
answers a private address is refused too. The class builds its transport on the first
turn, and `SitemapSite.aclose`, which the service backend awaits when it closes, closes
that transport; one passed in stays open.

## The table reader

`TableReader` reads a table or a view of a ClickHouse that a team runs itself, over
that server's HTTP interface: a document is one row, and the reach is one origin, one
table and the columns the profile maps. It needs no mapping and no `ToolCaller`.
`TableSource` is its reader class in the service worker's `READERS`, under the name
`table`: it admits a profile and answers a new `TableReader` for each turn. The
profile's keys and the reader's rules are in the
[guide](../guides/document-worker-as-a-service.md#a-table-of-documents-in-a-teams-own-clickhouse).

One reader over a table serves every source a team can write into a table, so no
vendor needs a connector of its own. The team's job owns the upstream's API, its
credential and its schedule; the reader owns only the copy.

**Contract.** A profile holds to table contract 1 (`readers/table_contract.py`): it
declares `contract: 1`, an `access` mode, `namespace` or `per_document`, and a
`deletion_mode`, `column` or `snapshot`, and names exactly one namespace. A profile that
breaks a rule raises `ProfileRefused` with the rule's code when it is loaded: before
its types are read for the keys it declares, and after them for the columns a mode
needs. `ServiceBackend` adds the profile's file name, so the worker stops at start with
`invalid reader profile <file>: <rule> (<code>)`, and `spec-check` reports the code as
its finding's.

**Binding.** A profile names the one namespace it serves and, with a `container` column,
the values of that column it serves; both are inside the digest an administrator
approves. `TableSource.reader` raises `tool_not_allowed` before any request for a
binding in another namespace, for one whose single item is not one of those values,
and for a `selected` source. Without a `container` column the only item is `*`. The
assignment alone therefore cannot point an approved profile at another namespace or
another container. It raises `tool_not_allowed` too, with a log line that names both
sides, when a `per_document` profile is bound to an assignment that is not mirrored, a
`namespace` profile to a mirrored one, or a `per_document` profile to an assignment whose
`permission_lag_bound_s` is longer than the profile's `permission_lag_s`. The age up to
which a row's list is sent is that bound, or the profile's lag from a server that sends
none.

**Statements.** The statements are built once, when the profile is loaded, from the
profile's database, table and column names, each of which matches
`^[A-Za-z_][A-Za-z0-9_]*$`. A column is written with its database and table, so a
column named as one of a statement's aliases still reads as the column. Every value is
a query parameter that the ClickHouse server parses by its declared type
(`{id:String}`), sent escaped beside the statement and never written into it. Each
request that reads the table sets `max_execution_time`, `max_result_rows` and
`max_result_bytes` with the overflow modes `throw`. Every request asks for
`FORMAT JSON`, whose answer parses only when it was written to its end and whose
`rows` must equal the rows it holds.

**Session.** A turn's first statement reads the session's `readonly` setting. 2 is the
only value that goes on: 0 is a user that can write, and 1 is a user that cannot set
the limits above. That statement sets none of them, so a session at 1 answers it and
is refused with `tool_not_allowed`. The password is read from the profile's file
before that statement and sent in the `X-ClickHouse-Key` header.

**Listing.** With a `fresh_until` column, `list_since` first asks whether the newest
value among the item's rows has passed by the server's clock, and raises
`upstream_unavailable` when it has. It then lists in two legs and yields a `Page` for
each statement. The walk names every row newest first; the listing by change names,
oldest first, the rows written since the walk began:

```sql
SELECT <id>, <updated_at> [, <revision>, <deleted>, <private>, <acl_checked_at>]
FROM <database>.<table> [FINAL]
WHERE (<updated_at>, <id>) < ({at:DateTime64(3)}, {id:String})
  AND <updated_at> >= toDateTime64(0, 3) [AND <container> = {item:String}]
ORDER BY <updated_at> DESC, <id> DESC LIMIT {page_rows:UInt32}
```

The listing by change is the same statement with `>`, `ORDER BY <updated_at>, <id>` and
no lower bound, as its cursor never goes below 1970. A time before 1970 has no
milliseconds since 1970 for a cursor to hold, so neither leg lists such a row. Both keep
only rows whose id is 1 to 2,048 bytes. A cursor is the pair, so rows that share one
time are each listed once. Its time is sent as seconds since 1970 with a fraction, which
reads the same in every time zone; a walk's first statement sends the last millisecond a
`DateTime64(3)` holds. A row marked deleted, or marked private under a profile without
`allow_private`, is in the page's `gone` list and not among its items, so the engine
never fetches it and retires the copy it holds. A private mark that is `NULL` reads as
private. An item's revision is the `revision` column, and the row's time when the
profile maps none. A revision that is not UTF-8 is listed as none, so the engine fetches
the row and the fetch refuses it.

A `per_document` profile's listing reads `acl_checked_at`, and an item's revision folds
it in as `@acl:<milliseconds>` (`@acl:-` for `NULL`), so a row whose list alone was read
again is fetched and uploaded with its new list. A mirrored source's every turn is full,
so each listing reads every row's check time. The reader's `revision_carries_access` is
true, so the engine does not fetch a row whose copy holds its revision to read its list
again: that copy has the newest list the table holds.

A call starts a walk when its checkpoint holds none the reader wrote, or when it is
`full` and neither a walk nor the listing by change after one is open. The walk's first
row is the table's newest, and the listing by change starts after it: a row edited after
the walk passed its old place has moved above the walk's start, where the listing by
change names it at its new revision. Once that listing reaches its end, the next one
starts 60 seconds before the newest row it named, so a row written slightly out of order
is still named. Any other call lists by change first and then goes on with an open walk,
leaving out the rows that listing named below the walk's cursor, so a backfill that
takes many turns lists the newest rows first and keeps up with edits while it runs. A
call that ended the walk it started lists by change to the end after it, and only that
call's last page is `complete`. So a call names a row twice only when the row moved
during the call. Every page's checkpoint holds where the call stopped, so a call that
goes on from it lists what the rest of that call would have, on a table nobody wrote in
between, as the harness's checkpoint replay asks
([cursor steps](source-contract.md#qualification)). The complete call named every row
the table held while it ran but one that an edit moved, while the walk ran, above the
walk's cursor to a time no later than its first row; a row written while the walk ran at
such a time is named by a later listing by change within 60 seconds of it, or by the
next walk. So the engine asks the table about each copy a complete call did not name
(`still_held`), and reports absent only those whose id no row of the item that the
source may read holds. A walk that took more than one call is never complete, so its
turns retire nothing by absence. One call lists 1,000 pages at most and leaves `more`
true on its last page when rows are left. When that bound cuts the listing by change
after a walk, the next call, full or not, goes on with that listing instead of walking
again, and ends the full listing without `complete`.

The checkpoint is version 2: the listing by change's position and the walk's, each a
time and an id held in base64, with no walk position when none is open, and whether the
listing by change after a walk is open. The listing by change's position is the walk's
first row until that listing starts. A position with an empty id is a finished listing
by change, which the next call starts 60 seconds before. Under `body_format: object`
each listed row also carries the checkpoint after it (`Listed.checkpoint`), the walk
going on below a row of the walk and the listing by change above a row of that listing.
A turn that gives up a row's file commits the checkpoint of the row listed before it and
ends once it fetched another row of the file's page or passed a file of the same leg,
which each page names (`Page.leg`), so the next turn lists from right before the file.
Otherwise it commits the row's own and goes on, so a turn passes one file of each leg at
most. A resumed walk is why: before each walk page its listing by change fetches the
rows written since the last turn and names the newest row again, so ending at a file
heading a walk page would end every turn there, and so would a pass of the newest row's
file, which every turn makes again, if it counted for the walk. A file the turn has no
time left for is passed so too, counted `too_large` although a turn with nothing to read
first could carry it. One id of 2,048 bytes fits a commit whatever characters it
holds; when both positions hold ids too long for the commit together, the listing by
change keeps only its time, so the next call lists some of its rows again and skips
none. A checkpoint the reader did not write, one of an earlier worker release included,
starts a walk, in which the rows whose copies have their revision upload nothing. A
listed row without a time or an id raises `upstream_unavailable`, because no cursor can
pass it. A row out of its leg's order raises `protocol`: the cursor holds milliseconds,
so no later page would name that row. The `columns` check refuses a time column finer
than a millisecond, which would cause it, before the first read. A full page that does
not move its leg's cursor raises `protocol` too.

A `snapshot` profile's call that starts a walk reads the item's row count, as the
listing bounds its rows, from 1970 on, with the walk's first page, as a scalar subquery
of that page's statement, and once more after the call's last page. That page is
`complete` only when both counts and the rows the call named are equal. A row written or
removed during the call changes one of them, and the reader logs
`table snapshot changed during its listing` with the three numbers. A count that fails
with `timeout` or `upstream_unavailable`, or answers with no number, says nothing either
way: the page is not `complete`, the reader logs `table row count unread` with the code,
and a first page that named no count is followed by no end count. A row added above the
walk's first row and another removed below its cursor change none, and the call then
named the table as it ended. A row named twice because an edit moved it after the walk
passed it, and two rows of one key and one time, named once and counted twice, leave the
numbers unequal, so such a call is never complete: it fails closed, and retires nothing
by absence. A row an edit moved past the walk's cursor is named by neither leg; when
other changes balance the numbers again, such as another row named twice, or a row added
above the walk's first row with one the walk named removed, `still_held` keeps its copy.
A `column` profile reads no count. The reader's `absence_retires` is true for `snapshot`
and false for `column`, and the engine reports no copy absent for a reader whose absence
retires nothing ([the engine's turn](#the-engines-turn)).

**Fetch.** One statement by the row's id, with the container predicate repeated, which
reads the deleted and private marks again: no row, a row that is marked and a row whose
body is `NULL` refuse with `protocol`, which costs the one document. A row whose text
or revision, or the title, link or a tag the reader keeps, holds half of a surrogate
pair is not UTF-8 and refuses with `protocol` too. A title, link, date or revision that
is `NULL`, and a date before 1970, read as none. The statement answers an empty body
for a row over 4,000,000 bytes, and `fetch` raises `too_large`. The document's date is
the `date` column, and the row's time when the profile maps none. Its format is the
row's `body_format` column, or the profile's `body_format` when the row names none: a
`text` row is sent as `text/plain`, a `markdown` row as `text/markdown`, and an `html`
row converted to Markdown, `too_large` when that is over the bound, with the elements
its conversion left out ([HTML conversion](#html-conversion)). Any other format raises
`protocol`, logged once a turn with its length. Its tags are the row's, without a tag
over 64 characters, a tag that starts with a prefix the put sets itself, and any tag
after the 32nd. The `created_at` column is read as a time and the `author` column as a
content column, so a field profile reads the author only when it keeps it; the engine
sends both only to a server that lists `put_dates`.

A `per_document` row is read with its access columns. A row whose `acl_checked_at` is
`NULL`, or whose lists are no arrays of strings, or whose `acl_anyone` is neither 0 nor 1,
raises `access_missing`, and one whose list was read longer ago than the age above raises
`acl_stale`, each by the worker's clock: the engine counts it under its code, sends
nothing of it and goes on, and the copy keeps the list it holds until that list passes
the server's bound. Any other row's document carries its list, each entry trimmed and a
blank one left out, with `checked_at` from the row.

**Field profile.** A profile with `fields` reads a row as the record of the columns its
keep paths name, each a plain column name: the fetch statement selects those columns
and no other content column, and reads the row's time, date, revision and marks as a
profile without `fields` does. The record goes through the
[field profile](mcp-source-worker.md#field-profiles), and the copy's title, link, tags
and text are its columns of the names the profile maps, after the redactions. The text
is the record's rendering when the body column is not kept as text. A row the profile
cannot be applied to raises `profile_refused`, which costs the one document.
`loom-source-sync spec-check --profile` checks the field profile as the reader does.

**Issue threads.** A profile with a `thread` block reads each row as an issue thread:
the fetch statement selects its thread columns as `thread_<key>` beside the document's
own, and the document's text is the record they make with the title, body, link, author
and creation time (`table._thread_record`), sent under the issue thread's media type for
the server to compose ([an issue thread](#an-issue-thread)). The statement bounds the
body, the comments and the changes together, each NULL counted as empty, and answers the
three empty for a row over 4,000,000 bytes. A comment's or a change's link the put's
link rule refuses (`issue_thread.record_link`), as the mapped reader's, is sent empty. A
comments or changes value that is no JSON array of objects raises
`shape_column_invalid`, a labels value that is no array of strings `protocol`, and a row
with no creation time or date `shape_record_incomplete`. The columns check reads the
thread columns as it reads the mapped ones. A profile with a thread and no `body` column
is refused at start (`shape_columns_missing`), as is one whose `body_format` is not
`text` or that maps a `body_format` column or `fields`.

**Removal.** `removed` answers `gone` for a row the table marks deleted or private,
when this reader's listing read a page before it. A row that is absent by its id
answers `unknown`: only a complete listing shows absence. Every failure but a rate
limit answers `unknown`; a rate limit raises `rate_limited`, which ends the turn as at
any step. `still_held` reads the newest row of the item of each id of a batch, with its
marks, in one statement, each id a parameter, and answers the ids whose row is not
marked deleted, nor private under a profile without `allow_private`: the copy of a row
an edit marked while it moved past the walk is reported absent. `held_batches` cuts the
batches: 500 ids at most, under the 1,000 URL fields a ClickHouse server reads by
default, whose parameters take 32 KiB of the request's URL at most as they are sent,
escaped and percent-encoded. Short ids go hundreds a statement and ids of the longest
size and the most escapes go two, and with the longest item the URL stays within the
65,536 characters of query the HTTP client sends:

```sql
SELECT <id> AS id[, <deleted> != 0 AS deleted][, <private> != 0 AS private]
FROM <database>.<table> [FINAL]
WHERE <id> IN ({id_0:String}, ...) [AND <container> = {item:String}]
ORDER BY <updated_at> DESC LIMIT 1 BY <id>
```

A failure raises its code, which ends the turn before any copy is reported absent.

**Failures.** A 429, or a 503 with `Retry-After`, raises `rate_limited`. A connection
that fails, any other status that is not 200, a redirect, a compressed answer, an
answer that does not parse to its end or carries an exception, a name that resolves to
no address the profile allows, and an `http` origin at an address that is not this
machine's raise `upstream_unavailable`. A password file that cannot be read raises
`reconnect_required`. None of these retires a copy.

**Construction.** `TableSource(profile)` is what the worker calls. Statements go
through a transport that reads no proxy setting. The name is resolved by
`resolve_public_address`, or by the system's resolver when the profile sets
`allow_private_address`, and the reader checks the resolved address against the
profile itself. The keyword arguments `transport`, `resolve` and `pages_per_call`
replace those for a test. The reader keeps nothing on the worker's disk: its
checkpoint is the turn's state in Loom.

## The engine's turn

`run_turn(loom, backend, readers=..., digests=..., limits=..., now=...)` runs one turn of
one source and answers a `TurnReport`. It uses the six turn ops:
[`knowledge.source.worker.claim`](../reference/operations/knowledge.md#knowledgesourceworkerclaim),
[`.stored`](../reference/operations/knowledge.md#knowledgesourceworkerstored),
[`.put`](../reference/operations/knowledge.md#knowledgesourceworkerput),
[`.commit`](../reference/operations/knowledge.md#knowledgesourceworkercommit),
[`.renew`](../reference/operations/knowledge.md#knowledgesourceworkerrenew), which renews
the turn's upstream share, and
[`.put_identities`](../reference/operations/knowledge.md#knowledgesourceworkerput_identities),
which sends an identity turn's pages.

- `loom` is a `LoomOps`. `ToolCallerLoom` sends each op as `{"op": ..., "arguments": ...}`
  through the server's generic op tool, so a worker beside an account host reaches Loom
  through the host's tool channel alone. That tool leaves an empty string or list out of
  an answer, so the engine reads a missing one as empty.
- `ToolCallerLoom` is given `call_tool`, which answers the tool's result. The server
  answers a refusal as an error result, and a failure it names, such as
  `MODEL_CALL_DEFERRED`, as a JSON-RPC error whose `data` holds the `code` and
  `retry_after_s`. `call_tool` answers that JSON-RPC error as an error result with the
  `data` as its structured content, so both reach the client in one shape. It raises
  `ReaderError` for any other failure of the channel.
- `backend` is a `SyncBackend`: it holds the connection and gives the engine a reader.
- `now` reads the clock the readers' deadlines are measured on.
- `wall` reads the time of day, `time.time` by default, which the age of a stored
  access list is measured on.

A turn, in order:

1. **Claim.** `claim` names the readers and the profile digests the worker holds. An
   answer of `none` ends the call with the wait and the sources that wait for a person.
   A server that does not serve the ops ends it with `unavailable`: no other op is sent,
   and the engine logs one line a day in a process.
2. **Bind.** `backend.bind` is given a `SyncBinding` built from the claimed source. A
   refusal is committed as the turn's `error` with `done`, and nothing is read.
3. **Stored.** The engine reads every page of `stored`: per document id, the copy's
   revision, whether it is searchable and when its access list was read.
4. **List.** `list_since` is given the claim's checkpoint and `full`. A listed document
   whose copy is searchable and has the listed revision is skipped, unless a mirrored
   source's list is due again ([access lists](#access-lists)). Any other is fetched, and
   uploaded unless its copy is searchable and has the fetched revision: in the next
   `put_batch` when the claim answer lists `put_batch`, and with `put` otherwise or once
   the server answered `put_batch` 404. A document the reader fetched under another id,
   a page that redirected, is compared with the copy at that id and never with the
   listed id's; its upload names the listed id as `moved_from` while the source holds a
   copy there, so a first-run window keeps out only a document the source holds nowhere
   ([assigned sources](source-governance.md#assigned-sources)). Once the source holds it
   at its revision, the listed id's copy is reported `gone`, and the full listing's
   absence check counts the new id as listed. A new id on the exclusion list is not
   uploaded, and the listed id's copy is reported `gone` at once. A text over 64 KiB is
   sent as one gzip member. An upload declares the
   document's `mime_type`, `text/plain` unless the reader set `text/markdown`, and
   carries the document's `tags`. An upload the server refuses for the one document, as
   for a tag it does not store, is counted `failed`. Before each upload the engine asks
   `backend.still_bound`; `false` ends the turn with `reconnect_required`. After each
   page, the uploads still waiting for a batch are sent, then one `commit` carries the
   next `seq`, the page's checkpoint and the counts so far, so no checkpoint passes a
   document whose upload was not answered. Once a fetched document's conversion left an
   element out, each commit also carries `dropped_elements`, the turn's total by kind so
   far, with no feature word: a server that does not read it names it in
   `ignored_args`, and the next commit to one that does carries the whole total. The
   server refuses a kind outside `DROPPED_KINDS` with 422 and shows the last commit's
   total as the source's `sync.dropped_elements`. A batch holds `SyncLimits.batch_entries`
   uploads (500) and 16 MiB at most, and goes under the `Idempotency-Key`
   `<claim digest>:<n>`, the first 32 hex digits of the claim's SHA-256 and the batch's
   number in the turn, so neither the key nor the replay cache names the claim. A batch
   refused whole for its size or its input, or answered `BATCH_SPLIT`, is sent again in
   halves until the entry at fault goes alone. An entry the server answers
   `not_attempted` as the first of its batch, or after one it did not answer `failed`,
   was deferred at the call's unfurl deadline: it and the rest go again in batches no
   larger than that one, each under a deadline of its own. The batch is also sent with
   the turn's first upload to an id with no copy, whose answer says whether the
   namespace is over its budget, and with its first past the claim's
   `remaining_documents`, whose answer says whether the source is at its cap, before the
   turn fetches more such documents. A refusal of embedding that starts partway through
   a turn can still cost up to a batch of fetches more than a turn of puts. A reader
   failure that ends the turn sends the batch before the last commit, so the next turn
   fetches none of it again, except `reconnect_required`, as nothing more goes under a
   binding that is gone, and `access_revoked`, whose last commit retires every copy of
   the source. After a 404 for `put_batch` no `put` is sent past the turn's deadline;
   the page is not committed, and the next turn reads what was not sent.
5. **Bounds.** The turn stops reading after `SyncLimits.documents_per_turn` uploads
   (500), or 30 seconds before the claim ends, also when that time cuts a reader's
   request after a commit of the turn landed. A turn whose claim answer lists
   `put_batch` stops listing and fetching sooner, by the 180 seconds a batch may take to
   answer (`BATCH_TIMEOUT_S`) or by half its reading time when that is less: the time
   the batch its deadline cuts, and the one a reader failure sends, have to answer
   before the last commit's 30 seconds. A claim of 390 seconds or more
   (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`, 600 by default) keeps the whole 180
   seconds, so a call answered at its first try lands before them; a shorter one keeps
   half its reading time, which a slower answer can outlast. An entry's wait that would
   end after the turn stops reading ends the turn as a rate limit does. No call of one
   send of the queue but its first, sent again for a split, a failed entry, a deferral
   or a wait, starts after it, and no call at all once a call of the turn answered after
   it, which spent the time kept for one call: the page is not committed, and the next
   turn reads what was not sent. A client wait can still outlast the claim. The turn
   then ends `lost`, and the next turn finds in `stored` what was written. When the
   uploads reach the bound while a batch holds some of them, the batch is sent and the
   bound read again, so a mirrored refresh spends none of it, as by `put`. The page that
   was cut is not committed, so the next turn lists it again, and the turn ends with
   `listing: partial`. A reader that stops at its own bound leaves `more` true on its
   last page. That page is committed, and the turn ends with `listing: partial` too, so
   the source is due again at once and the next turn goes on from the cursor. Time that
   ends once the listing's last page is committed cuts no page: the listing is complete,
   and only the absence check that follows it is cut. That check sends no batch, so it
   reads until the last commit's 30 seconds in every turn, and so does the qualification
   of a turn that binds a revision of the spec, which lists nothing.
6. **Removals.** A page's observations ride its commits, at most 40 a commit, and the
   page's checkpoint is committed with the last of them. A commit that fails moves no
   cursor: the last commit carries the checkpoint of the last commit that landed, so the
   next turn lists that page, and reports its removals, again. `absent` observations
   follow the last page.
7. **Done.** The last commit is `done`, with `listing: complete` when the listing reached
   its end and, when the turn failed, its `error`. From a bound reader that is a
   `ReportsOptions` it also carries `reader_options` and `reader_stats`, and it carries
   `absence_cut` when the turn's time cut the absence check, `absence_checked` when
   that check ran to its end, `absence_retires: false` when the turn retires no copy by
   absence, and `held` when the turn kept its cursor
   ([a held cursor](#the-engines-turn)); a server that does not read them names them in
   `ignored_args` and records the rest.

The engine reports a removal only for a copy the source holds, and only on evidence:

| Observation | Evidence                                                                                                                                                                                                                                                                                                                                                                           |
| ----------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `gone`      | A page's `gone` list names the id, its fetch failed with `protocol` or `not_found` and `removed` answered so, or its fetch answered the document under another id that the source now holds                                                                                                                                                                                        |
| `denied`    | Its fetch, not a follow-up call of it, failed with `denied`                                                                                                                                                                                                                                                                                                                        |
| `absent`    | A listing that this turn read whole, of a `listed` source in a `full` turn, did not name the id, the reader's `absence_retires` is true, `complete_enumeration` is proven for a reader that says `removal_needs_proof` (the claim's `proven` names it and the qualification the turn ran, if any, proves it), and a `ConfirmsAbsence` reader's `still_held` did not name it either |

A reader that is a `FollowsMoves`, and whose `follows_moves` answers true, may fetch a
listed document under an id the listing does not name, and only the upstream tells
which. The absence check counts each id a fetch named as listed, and a fetch that
failed after the move still names the id through `moved_to`. After `over_cap` or
`over_budget` a listed document that holds no copy is not fetched. When a full listing
leaves a copy unnamed, the engine asks the reader's `locate` about those documents, one
at a time in listing order, and counts each id it names as listed, until no unnamed
copy is left. A document that `over_cap` kept out and that lives at such an id also
counts `over_cap_moved`: the copy there stays as it was made.

A reader that is a `ConfirmsAbsence`, and whose absence retires a copy, may leave out of
a complete listing a document that moved while the listing ran, as the table reader's
walk does. The engine then asks its `still_held` about the copies still unnamed, in id
order, one of the batches its `held_batches` cuts to fit one request a call, each call a
step of the turn's share, and reports absent only those the upstream no longer holds. A
failure ends the turn with its code, and the turn's time cuts these questions as it cuts
the mover's.

The absence check, the read of every copy and those questions, follows what the source
holds and lists and not what the turn stores, so the turn's deadline bounds it. A turn
whose time ends before the check reported a copy reports no `absent` and still ends
`complete`, whether the time ended by the commit of the listing's last page, inside the
read or at a question. The listing named every document, and a turn due again at once
would list the source from its start and run out of time at the same place. Its last
commit carries `absence_cut`, so the server reads the listing as no evidence about the
copies it did not name: a retirement the share guard holds stays held, and the source's
`sync.cut_reason` is `absence_check`. The turn still answers its request, an acceptance
included, and the source waits its interval: a request kept for the next turn would
start it at once, to be cut at the same place. The commit op refuses `absence_cut` on a
commit that is not `done`, on a listing that runs no absence check (one an `absent`
observation is refused on), and on a turn that reported a copy `absent`.

A reader whose upstream marks each document it deletes, a `column` table, sets
`absence_retires` false, and the turn reads a version 2 mapping's reader the same way
until the claim names `complete_enumeration` proven (`removal_needs_proof`), and in a
turn whose own qualification does not prove the word: the engine sends no `absent`
observation for it, and a copy its listing no longer names stays. Its check still reads
every copy after a listing read whole, and the last commit carries `absence_checked` only
when the listing named each one, so a changed field profile's mark stays while the copy of a
dropped row is left. That commit also carries `absence_retires: false`, which clears a
retirement the share guard held for the source, as one held while the profile was
`snapshot`: no listing of the reader reports those copies absent again. Every other
reader sets it true.

A listing is read whole when one call of `list_since` read it from its start to its
end, its last page is `complete` and it named at least one document. A time-out, a
listing that was cut, a listing that is not `complete` and an empty listing report
nothing. A turn that goes on from a pending cursor reports no absence either: its pages
name only the rest of the listing, and the engine keeps nothing of the turn before it.
Only a turn whose check ran to its end says so on its last commit (`absence_checked`),
so the server takes no other complete listing as one that judged every copy it did not
name.
A `full` turn that starts from the checkpoint a finished listing left starts the listing
over, so each such turn can read it whole.

A `listed` source whose full listing does not fit one turn therefore reports no
`absent`: a document that left its listing keeps its copy until a full turn reads the
listing in one call.
A reader that sets `absence_retires` false, a `column` table's, reports no `absent`
either, whatever its listing named. A reader that says `removal_needs_proof`, a version 2
mapping's, reports `gone` only when the claim's `proven` names `removal_evidence`, and
`absent` only when it names `complete_enumeration`: the words the conformance harness
proved for the spec, less any word that a qualification the turn ran did not prove. A
server that names no `proven` proves nothing, and the turn retires nothing on such a
reader's word.

What is counted and what ends the turn. A row for a `put` answer holds for a `put_batch`
entry answered the same way, or answered `failed` with that refusal's code. The word of a
reader's thread shape is `issue_thread_put` for a reader of issue threads and
`email_thread_put` for a reader of email threads:

| Event                                                                                                                                           | Result                                                                                                                                                                                                    |
| ----------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A fetch fails with `protocol`, `denied` or `not_found`, or `put` is refused with `SOURCE_ADDRESS_TAKEN` or as invalid input                     | `failed` counts the document and the turn goes on                                                                                                                                                         |
| A fetch fails with `upstream_unavailable`, or with `timeout` before the turn's deadline                                                         | `failed` counts the document and the turn goes on; the third such fetch in a row ends the turn with its code, the page it was on not committed                                                            |
| A follow-up call of a fetch fails                                                                                                               | `failed` counts it under `follow_up_failed`, with no `denied` or `gone`; `upstream_unavailable` or `timeout` holds the cursor and counts toward three in a row, as at a fetch                             |
| A fetch fails with `too_large`, `put` answers `too_large`, or the `put` is over `SyncLimits.max_put_bytes`                                      | `too_large` counts the document and the turn goes on; a `put` over the bound is not sent                                                                                                                  |
| `put` answers `over_cap`                                                                                                                        | `over_cap` counts it and each later document with no copy, which is not fetched and gets no put                                                                                                           |
| `put` answers `over_budget`                                                                                                                     | `over_budget` counts it and each later document that needs an upload; no `put` is sent                                                                                                                    |
| `put` answers `access_missing`                                                                                                                  | `access_missing` counts it and the turn goes on                                                                                                                                                           |
| A fetch fails with `access_missing` or `acl_stale`                                                                                              | The code counts the document, no `put` is sent, and the turn goes on                                                                                                                                      |
| A fetched document carries an access list and the claim answer does not list `access_lists`                                                     | `withheld_n1` counts it and no `put` is sent                                                                                                                                                              |
| A fetched document is an issue thread's record and the claim answer does not list `issue_thread_put`                                            | `withheld_n1` counts it and no `put` is sent                                                                                                                                                              |
| A fetch fails with `shape_record_incomplete` or `shape_column_invalid` and the claim answer does not list the word of the reader's thread shape | `withheld_n1` counts it and no `put` is sent                                                                                                                                                              |
| A fetch fails with `shape_record_incomplete` or `shape_column_invalid` and the claim answer lists the word of the reader's thread shape         | `failed` counts the document under that code and the turn goes on                                                                                                                                         |
| A fetched document is an email thread's record and the claim answer does not list `email_thread_put`                                            | `withheld_n1` counts it and no `put` is sent                                                                                                                                                              |
| A fetched document is an email thread's record from a mailbox the claim answer does not name admitted, or `put` answers `mailbox_refused`       | `mailbox_refused` counts it, no `put` is sent, and the turn goes on                                                                                                                                       |
| `put` answers `invalid_format`                                                                                                                  | `failed` counts the document under `invalid_format` and the turn goes on                                                                                                                                  |
| `put_batch` is refused whole with 413 or 422, or an entry of a call of several is answered `BATCH_SPLIT`                                        | The batch, or what the answer left of it, is sent again in halves until the entry at fault goes alone and is counted as its `put` would be; `BATCH_SPLIT` for a lone entry ends the turn with `internal`  |
| A `put_batch` entry is answered `failed` with `retry_after_s`                                                                                   | The engine waits once a flush and sends that entry and the rest under the next key; a second wait, one over 60 seconds or one that ends after the turn stops reading ends the turn as `RATE_LIMITED` does |
| A `put_batch` entry is answered `not_attempted` as the first of its call, or after one not answered `failed`                                    | The server deferred it at the call's unfurl deadline: the engine sends it and the rest under the next key, and the turn goes on                                                                           |
| `bind`, the listing or a fetch fails with any other code that a commit's `error` can name                                                       | The turn ends with that `error` and `listing: partial`                                                                                                                                                    |
| `bind` or the listing fails with `too_large`, `denied` or `not_found`                                                                           | The turn ends with `protocol`                                                                                                                                                                             |
| The reader fails with `upstream_disabled`                                                                                                       | The turn ends with that `error` and the mapping's `disabled_action` when the claim answer lists `upstream_disabled`, and with `upstream_unavailable` and no `disabled_action` otherwise                   |
| An op answers what the engine does not know, or is refused with another code                                                                    | The turn ends with `internal`                                                                                                                                                                             |
| An op is answered `RATE_LIMITED`, or a `put` or `put_batch` is answered `MODEL_CALL_DEFERRED`                                                   | The client waits `retry_after_s` once; a second answer, or a wait over 60 seconds, ends the turn                                                                                                          |
| The channel fails under a `put_batch`, or it is answered `IDEMPOTENT_IN_PROGRESS`                                                               | The client sends it again once under its key after 1 second, or asks again at waits that double from 1 second for 180 seconds in all; past that the turn ends with `internal`, or as for a wait           |
| An op is answered `CLAIM_LOST`                                                                                                                  | No further op is sent                                                                                                                                                                                     |
| An op after the claim is answered `UNKNOWN_OP`                                                                                                  | No further op is sent, the turn's last commit included, and the claim ends by its age; except `put_batch`, which sends the batch and the rest of the turn by `put`, none past the deadline                |

A `timeout` at or past the turn's deadline, once a commit of the turn landed, is the
bound of step 5, not a failure. Before any commit it ends the turn with `timeout`, so a
request that never answers backs the source off instead of cutting every turn at the
same place.
A fetched text that is not UTF-8 also counts its document `failed`. Each commit once a
document failed carries `failed_reasons`, the turn's failed documents by reason so far:
the fetch's code, `follow_up_failed`, `invalid_text` for a text that is not UTF-8,
`invalid_format` for an issue thread's record the server's format refused, or the
refusal of the `put` or of a `put_batch` entry in lower case (`checks_required`,
`source_address_taken`, `validation_failed`). The source's `sync.failed_reasons` shows
the last turn's.

The upstream's rate limit ends the turn at any call. The page it was on is not
committed, so neither its removals nor its cursor are, and the turn's last commit
carries the upstream's answer (`rate_limit_answers`). A document it cut is not counted.

**A held cursor.** A document whose fetch, or a follow-up call of it, failed with
`upstream_unavailable` or `timeout` may read at the next pass. When the claim answers
`cursor_hold_left` above 0, the page it was on commits its removals with the checkpoint
the page started from, the turn ends with `listing: partial`, and its last commit says
`held`. The server starts the next turn a minute later, or at once on a request, and
that turn lists the page again. The server counts the turns that held the cursor since
it last moved, a turn that ended on it without holding it counting none, and answers
`cursor_hold_left` as 3 less that count, so after three of them the turn commits the
page and moves on, the document counted failed until a listing names it again. A commit
that moves the checkpoint gives the passes back, and a server that answers no
`cursor_hold_left` holds no cursor. A full listing held on any page but its first goes
on from that page's cursor, so, as for any listing that does not fit one turn, that pass
reports no `absent`. A turn that gives up a file on such a page commits no checkpoint
inside it (`Listed.checkpoint`), which would pass the failed document too: it ends at
the file, and its last commit says `held`. Once `cursor_hold_left` is 0, it commits the
checkpoint before the file.

After `over_cap` and `over_budget` the turn still updates what it can, reports
removals and ends without an error. When an answer that asks for a wait ends the turn,
the last commit has `listing: partial` and no error, so the next claim goes on from the
checkpoint. While builds are replaced, one build may serve the claim and an older one
answer a later op as unknown. That says nothing about the source, so the turn stops
without its last commit and the source keeps its status, except for `put_batch`: the
turn sends the batch and the rest of its uploads by `put`, none past its deadline, and
ends as a turn of puts does.
`SyncLimits.max_put_bytes` is the longest `put` the backend's channel carries, measured
as the JSON of the op's arguments; a backend with no cap leaves it unset.

The engine keeps nothing between turns. A turn that stops anywhere, a killed process
included, is resumed by the next claim from the last committed checkpoint. A document
uploaded before the stop is skipped from `stored`, or its `put` answers `unchanged`.

### Access lists

A reader may fetch a document with its upstream's access list (`SyncDocument.access`):
the mapped reader does when its mapping names an access path. Where the list goes
depends on two words of the claim: `access_lists` among the claim answer's
`server_features`, which a server lists once it stores the list a `put` carries, and
the turn's `access`
([access lists on worker uploads](access-lists.md)).

| `server_features` | Turn's `access` | A document with a list          | A document without        |
| ----------------- | --------------- | ------------------------------- | ------------------------- |
| no `access_lists` | any             | not sent, counted `withheld_n1` | uploaded                  |
| `access_lists`    | `namespace`     | uploaded without its list       | uploaded                  |
| `access_lists`    | `mirrored`      | uploaded with its list          | answered `access_missing` |

A server that stores no list would keep the copy for every reader of the namespace, so
the engine never sends it a document that carries one: the document is counted once a
turn and nothing is stored. The engine reads the word from the claim answer's one list
and from nothing else; an answer without the list, from an older server, lists nothing.
A namespace source's readers are the namespace's, as its namespace admin chose, so its
uploads carry no list. A `put` of a mirrored source carries every field of the list,
and the list counts toward `SyncLimits.max_put_bytes`.

A mirrored source's copy is trusted only while its list is younger than the turn's
`permission_lag_bound_s`, and every mirrored turn lists every document. A copy whose
list was read more than half the bound ago, by the `wall` clock, or that `stored`
answers with no `access_checked_at`, is not skipped at the listed revision: the
document is fetched and sent again, and the server writes the new list to the copy
alone and answers `unchanged`, or, in a batch, writes the copy whole with the vectors it
holds and answers `stored`. On a mirrored turn neither answer spends any of
`documents_per_turn`, so refreshing the lists of a large source is bounded by the turn's
time and not by its upload count. A namespace turn skips a copy at the listed revision
whatever its list's age, and so does a turn of a reader whose listed revision names when
the list was read (`RevisionCarriesAccess`, a `per_document` table): a list read again
upstream is a new revision, so a copy at the listed one holds the newest list there is.
A document such a reader lists at a new revision of the content its copy holds, which
its `content_revision` names, is sent for its list alone, and on a mirrored turn spends
none of `documents_per_turn` either. A revision that is empty names no content, so a copy
written again at one counts as an upload, except while its list is due: the engine cannot
tell a list sent again from a changed text, and on a mirrored turn spends none of
`documents_per_turn` on either, so at most one upload a due list passes the bound.

`source_worker/tests/test_sync_engine.py` runs the engine against a scripted reader and a
scripted server, which checks every request against
`source_worker/tests/fixtures/worker_ops.json`: the JSON Schemas of the seven ops.
`tests/unit/test_source_worker_wire_fixture.py` fails when that file differs from the op
models, and rewrites it when run with `LOOM_UPDATE_WORKER_OPS_FIXTURE=1`.

## Recording fixtures

`source_worker/qualification/record_mapped.py` records a server through a `ToolCaller`,
so a person runs it where the connection lives and no credential leaves that place. CI
never runs it.

```bash
python source_worker/qualification/record_mapped.py \
  --caller package.module:factory --mapping mapping.json \
  --out source_worker/tests/fixtures/mapped/<server id> \
  --scope <id> --empty-scope <id> --document <id> --missing <id> --truncated <id> \
  --denied <id> --name "<a workspace or person name>"
```

`factory()` returns the `ToolCaller`, whose `list_tools` and `call_tool` each take the
`deadline` keyword. The mapping is one the mapped reader runs: the recorder records tool
calls, so a mapping with an HTTP request is refused before any call, and so is one with
`list.levels` or `fetch.follow_ups`, because a recording holds no file for the calls they
add. The scope must list in exactly two pages, and the listing of what changed since must
fit one page: the recorder stops otherwise, because a recording holds one call of that
listing. The recorder writes the mapped tools' definitions (`tools.json`), one file a call
(`list_first`, `list_second`, `list_changed`, `list_empty`, `fetch`, `fetch_missing`,
`fetch_truncated`, `fetch_denied`), each with the call's name, arguments and result, and
`expected.json`: per document its id, title, link, revision, modified time and, for the
fetched one, the SHA-256 of its text.

Before anything is written, every upstream id, every cursor and every name given with
`--name` is replaced by a neutral value such as `doc-0001`, the same wherever it recurs.
A UUID is found in either spelling. Any other value is replaced as written and as a
link spells it: with `_` for a space, percent-encoded, or both. A number is never
replaced, so a server that names its rows by number is recorded from a workspace made
for the recording. The recorder stops when a call still holds one of the values in one
of those spellings. Tool
definitions are written as advertised, parameter descriptions included and without the
tool's own description, because their digest is what a mapping pins. Run `make format`
on the written files before committing them.

**Conformance fixtures.** The conformance harness
([qualification](source-contract.md#qualification)) replays a fixtures directory: a
`manifest.json` and one directory an epoch, `e0` for the upstream before a few seeded
changes and `e1` after them. `--epoch e0 --epoch e1` records the epochs in turn into
`<out>/<epoch>/`, waiting for Enter after `e0` while the changes are made, and replaces
values once for the whole run: a document keeps its neutral value in `e1` when one
listed before it was deleted, so the manifest's `expect` (the listed ids, the edited,
deleted and unchanged documents, the grants) names each document by one value. The
harness reads every `{name, arguments, result}` file of an epoch and answers a call by
its tool name and canonical arguments; `tools.json` and `expected.json` are not
exchanges. An HTTP reader's fixtures hold one `{"request": {"method", "path", "query",
"body"}, "response": {"status", "headers", "body"}}` file an exchange instead, answered
by method, path, sorted query and body. The recorder fetches one document an epoch: a
manifest that sets `watermark` also needs a fetch of every document of `e0` and of each
change in `e1`, which that cursor step's sync turns read.
`loom-source-sync qualify --fixtures-digest <dir>` prints the digest the block pins.

`source_worker/tests/test_mapping_proof.py` replays two recordings through `Replay`,
which refuses a call the recording does not hold:

- `source_worker/tests/fixtures/mapped/example/` is built by hand for a made-up server.
- `source_worker/tests/fixtures/mapped/wiki/` holds what an open-source wiki's protocol
  server answered for a wiki of made-up pages. `source_worker/mappings/wiki.json`, the
  reference mapping, reads it. The directory's `README.md` says how to repeat the
  recording.

`source_worker/qualification/stand_in_channel.py` is the `ToolCaller` of the second
recording. `Channel` stands between the reader and a server as an account host's
channel does: it lists the server's tools as advertised, and it raises `too_large` for
a result over its cap, `reconnect_required` when the account needs a sign-in,
`server_off` when the server is not enabled and `tool_not_allowed` for a tool the
host's policy refuses. `Stdio` starts the server as a local process. The proof test
puts `Channel` in each of those states over the recording, and the reader raises the
channel's code unchanged. The package never imports the module.

`source_worker/tests/test_reader_contract.py` holds the rules every reader keeps.

### Recording per person

`person_listing` ([in a qualification](source-contract.md#in-a-qualification)) is judged
on each person's own walk, so the recorder records one person and epoch at a time under
that person's connection, raw, into a directory outside the repository: a revocation is
made by hand between the epochs, and one upstream id keeps one neutral value only when
the whole tree is neutralized at once.

```bash
python source_worker/qualification/record_mapped.py \
  --caller package.module:factory --mapping mapping.json --scope <id> \
  --person a --epoch e0 --ground-truth ground_truth.json --raw-out /tmp/person-listing
python source_worker/qualification/record_mapped.py \
  --neutralize /tmp/person-listing --mapping mapping.json --scope <id> \
  --out source_worker/tests/fixtures/<set>/fixtures --name "<a workspace or person name>"
```

`--person` checks the ground truth before its first call: it reads, breaks none of
`judge`'s rules, names the person among `opens`, and only its revoked person records
`e1`; `--raw-out` inside the repository, an epoch already recorded, or one of the
single-credential flags (`--empty-scope`, `--document`, `--missing`, `--truncated`,
`--denied`) exits 2. It then writes `persons/<name>/<epoch>/`: the mapped tools'
definitions and one `{name, arguments, result}` file a call, in call order, of every page
of a full listing, read call after call while the last page says more is left as the
harness walks it, then in `e0` the ground truth's invariant item for an invariant person,
and in `e1` the revoked item. An open the upstream refuses is recorded as the refusal it
is; any other failure stops the run with nothing written, so a transient answer never
drops an item or reads as a refusal. The ground truth is copied to
`ground_truth.json` beside the tree.

`--neutralize` replays each person epoch's listing through the mapping and gives one
neutral value to the scope, each listed id, each cursor, each id of the ground truth and
each `--name`, across every person and epoch. Each person keeps the name `--person` gave
its directory, in the tree and in the ground truth, and a tree whose persons are not the
ground truth's exits 2. It writes the tree under `<out>/persons/` and the neutral ground
truth into `<out>/manifest.json` as `expect.person_listing`, keeping the rest of that
manifest, and writes nothing while a file still holds an upstream id or name, or a call
names a document or cursor the map did not reach. It exits 2 for an `<out>/manifest.json` whose `transport` is not `mcp`,
since the loader reads the tree in the manifest's transport, and for a tree that would
take `<out>` past the files or bytes the loader reads, counted with what `<out>`
already holds. Run `make format` on the written files before committing them.

## Related

- [MCP source worker](mcp-source-worker.md)
- [Document sources](document-sources.md)
