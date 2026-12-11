# A document worker as a service

A team's shared index has no agent and no person whose machine could sync it. An
operator runs the document worker as a service instead: one process with a service
account's token for Loom and, for each reader, the origin and the credential file its
profile names. This guide deploys it: write a profile, mint the token, assign the
source, start the process and read the status.

The worker is `loom-source-sync`, an entry point of the `loom-source-worker` package
([source worker](../../source_worker/README.md#running-the-sync-worker)). It claims the
sources assigned to its service account, one turn at a time, over `POST /v1/{op}`. It
opens no listener, writes no file and keeps no state: Loom holds each source's
checkpoint and status. What it holds and what it is trusted with are in the
[worker boundary](../architecture/mcp-source-worker-boundary.md#the-sync-worker).

## 1. Write a profile and print its digest

A profile is a JSON file: the reader to run and that reader's configuration.

```json
{
  "reader": "pages",
  "origin": "https://docs.example.com",
  "credential_file": "/run/loom-source-sync/credentials/docs-token"
}
```

- `reader` names a reader class the worker runs. A reader is registered under its name
  in `READERS` (`source_worker/loom_source_worker/service_backend.py`). The package
  registers `sitemap`, for
  [a public documentation site](#a-public-documentation-site-from-its-sitemap); a
  deployment adds its own there, as `pages` is here. The other keys are the reader's.
- `origin` and `credential_file` are the same for every reader: the upstream's
  `https://host[:port]`, and a file that holds its bearer credential. The worker sends
  the credential only to `origin` and follows no redirect. Leave both out for a reader
  that needs neither.

Put the file in the directory the settings name as `profiles_dir`, then print its
digest with the worker version that will run:

```bash
LOOM_SOURCE_SYNC_CONFIG=/etc/loom-source-sync/settings/config.json loom-source-sync --check
```

Each line is a profile's digest and its file name. `--check` parses the settings and
every profile, sends no request and needs no token. The digest is the SHA-256 of the
profile's canonical JSON, so it changes with any value and not with spacing or key
order. The worker claims only a source whose `profile_digest` is the digest of a file
there, so a profile nobody mounted reads nothing.

## 2. Mint the service account's token

The worker calls Loom as a service account: only a service account calling as itself
is answered a turn. Give its token the `writer` role on each namespace it syncs and no
role elsewhere ([tokens and grants](tokens-and-grants.md)):

```bash
loom mint-token --service-account --subject sa:docs-sync --org acme \
  --namespaces team-docs --roles writer --ttl-days 30
```

Store the token in the secret store that mounts it as the settings' `loom_token_file`:
a regular file owned by root or the worker's user, with mode `0400` or `0440`. The
worker reads the file before each request, so replacing the file rotates the token
without a restart.

## 3. Assign the source

A namespace administrator, not the service account, assigns the source to the service
account's subject with `knowledge.source.worker_assign`
([a service account's source in a shared namespace](../features/knowledge.md#a-service-accounts-source-in-a-shared-namespace)):

```bash
loom knowledge source assign --namespace team-docs --name handbook \
  --worker-subject sa:docs-sync --reader pages --ref docs --generation 1 \
  --profile-digest <the digest of step 1> --selection listed --item <the container's id>
```

| Field            | For a service                                                                                               |
| ---------------- | ----------------------------------------------------------------------------------------------------------- |
| `namespace`      | A shared namespace: every reader of it reads every copy, so assign only what all of them may read upstream. |
| `worker_subject` | The subject of the token of step 2.                                                                         |
| `reader`         | The profile's `reader`. A source approved on a profile for another reader ends `blocked`.                   |
| `profile_digest` | The digest of step 1.                                                                                       |
| `ref`, items     | Names a person reads in Loom. The reader's origin and credential come from the profile, never from these.   |

## 4. Start the worker

The settings file, named by `LOOM_SOURCE_SYNC_CONFIG`:

```json
{
  "loom_origin": "https://loom.example.com",
  "loom_token_file": "/run/loom-source-sync/credentials/loom-token",
  "org": "acme",
  "profiles_dir": "/etc/loom-source-sync/profiles",
  "poll_seconds": 60,
  "documents_per_turn": 40
}
```

`loom_ca_file` names PEM roots for a Loom served under a private CA. An unknown key, a
`loom_origin` that is not `https://host[:port]`, a `profiles_dir` that cannot be listed,
a file that is not a profile, a profile its reader does not admit and a token file that
cannot be read stop the process when it starts, with a message that names no value
([settings](../../source_worker/README.md#running-the-sync-worker)).

Run `loom-source-sync`, or the `source-sync` profile of `source_worker/compose.yaml`,
or the chart's second Deployment
([the sync deployment](../../source_worker/chart/README.md#the-sync-deployment)):

```bash
helm upgrade --install docs-sync source_worker/chart -f sync-values.yaml
```

The Pod has no Service and no ingress rule, and its egress is limited to the DNS servers
and HTTPS destinations the values list: Loom and each profile's origin.

One process runs one turn at a time. A second process under the same subject only
claims what the first left; for more throughput run more processes under more service
accounts, each with its own assignments. A subject is offered 2,000 sources at most.

## How the worker runs

- After a turn that ended, the next claim follows at once. When nothing is due the
  worker waits what the claim answered, `poll_seconds` at most. A turn that a rate limit
  of Loom ended is followed by the wait that answer asked, `poll_seconds` at most.
- A turn uploads `documents_per_turn` documents at most and ends `importing` when more
  are left; the next turn goes on from the checkpoint.
- A document whose upload is over the request cap of Loom (`LOOM_MAX_REQUEST_BYTES`) or
  of a proxy in front of it is counted `too_large`, and the turn goes on.
- An upload carries the document's text, its media type (`text/plain` or
  `text/markdown`) and the reader's tags for it. Loom stores the tags after the three
  that mark the copy as its source's (`source-kind:design_doc`, `source:<name>`,
  `source-id:<id>`), and they filter the library and a search as any document tag does.
  An upload with more than 32 tags, a tag over 64 characters or a tag that starts with
  `source:`, `source-id:` or `source-kind:` is refused: the document is counted
  `failed`, and the turn goes on.
- A document on the source's exclusion list is not stored and costs no fetch. Each
  claimed turn names the listed documents, and the worker drops them from the listing:
  one is not read, not uploaded, in none of the turn's counts and takes none of
  `documents_per_turn`. The worker keeps no list, so a change holds from the source's
  next turn with no restart. A worker that does not read the claim's list still reads
  the document when a listing names it: Loom answers the upload `unchanged` and writes
  nothing, and the turn counts it `unchanged` and goes on.
  `loom knowledge source exclude` puts a document on the list and takes it off
  ([excluding a document of a source](../features/knowledge.md#excluding-a-document-of-a-source)).
- Upgrade Loom before the worker. A Loom one release behind the worker ignores an
  upload's `tags`, so a copy written through it carries its source's three tags alone
  until the document's next revision is uploaded.
- `SIGTERM` stops the process. A request to Loom in flight is awaited to its answer and
  none is sent after it; a wait a rate limit asked for ends at once. A turn that is
  reading its upstream goes on until its next request to Loom, within the turn's lease,
  and is cut with the process when that outlasts the grace period: a read holds no
  write. The turn's lease ends by its age
  (`LOOM_KNOWLEDGE_SOURCE_SYNC_MAX_PASS_SECONDS`, 600 at the default), and the next
  claim resumes the source from the committed checkpoint.
- A call to Loom that fails during a turn, as it does while Loom restarts, ends the
  turn. When the turn's last commit still lands, as on another replica, the source shows
  `failed` with the reason `internal` and is retried after its wait. When it does not
  land, the turn's lease ends by its age. In both cases the next turn resumes from the
  committed checkpoint.
- A Loom that does not serve the turn ops is asked again every `poll_seconds`.
- The log has one line a turn: the source's namespace and name, the outcome and the
  counts. No claim, title or text is logged, and the process has no health endpoint.

How old a copy can be, and when Loom retires the copies of a source no turn verified,
is the same as beside a host
([how old a copy can be](document-worker-beside-a-host.md#how-old-a-copy-can-be)).

## Read the status

`knowledge.source.list` shows the source's `sync.status` to every reader of the
namespace, and the dashboard's source row shows the same
([every status](../features/knowledge.md#a-source-assigned-to-a-worker-subject)). For a
service:

| `status`          | `reason`                                                                  | For a service                                                                                         | Remedy                                                                                      |
| ----------------- | ------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `ok`, `importing` |                                                                           | The worker reads the source; `importing` goes on with the next turn.                                  | None.                                                                                       |
| `needs_reconnect` |                                                                           | The profile's credential file could not be read, or the upstream refused the credential.              | Replace the credential in the secret store, then run `sync_now`.                            |
| `blocked`         | `mapping_changed`                                                         | The assignment's `reader` is not the reader of the profile with its digest, or the reader refused it. | Correct the assignment, or mount the changed profile and assign the source with its digest. |
| `blocked`         | `tool_not_allowed`                                                        | The worker holds the profile and has no reader class of that name.                                    | Run a worker build that registers the reader, then run `sync_now`.                          |
| `failed`          | `rate_limited`, `upstream_unavailable`, `timeout`, `protocol`, `internal` | Loom, the upstream or the reader failed.                                                              | None: the turn is retried by itself, each wait twice the last up to six hours.              |
| `revoked`         |                                                                           | The reader reported that access was withdrawn; Loom retired the source's copies.                      | Assign the source again.                                                                    |

A source that shows no status and no `sync.last_synced_at` was never claimed. The
worker is not running, its token does not hold the writer role on the namespace or is
not a service account's own, its subject is not the assignment's `worker_subject`, or
no file in `profiles_dir` has the assignment's `profile_digest`: `loom-source-sync
--check` prints the digests the worker holds.

A worker whose claim fails syncs nothing and shows no status either. Its log has the
line `source claim failed: code=<CODE>`, once a day for each code: `AUTH_INVALID` for a
token Loom does not accept, such as one that expired, `UNAVAILABLE` when Loom cannot be
reached or the token file cannot be read, and `UNREADABLE` for an answer that is not
Loom's, such as a proxy's error page. Any other code is the error code Loom answered
the claim with.

## A public documentation site from its sitemap

The `sitemap` reader keeps a searchable copy of a public documentation site. It needs
no credential: it lists the pages the site's sitemap names and reads each page as any
visitor of the site would. The copy is ranked with everything else in the namespace and
answers while the site is down.

### The profile

```json
{
  "reader": "sitemap",
  "origin": "https://docs.example.com",
  "sitemap_path": "/sitemap.xml",
  "include_prefixes": ["/guide/", "/reference/"],
  "exclude_prefixes": ["/guide/archive/"],
  "max_pages": 5000,
  "max_page_bytes": 1000000,
  "delay_ms": 200,
  "path_tag_segments": 1
}
```

| Key                 | Value                                                                                                                      |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------- |
| `origin`            | The site's `https://host[:port]`. Required. A profile with a `credential_file` is refused.                                 |
| `sitemap_path`      | The path of the sitemap or of the sitemap index. Default `/sitemap.xml`.                                                   |
| `include_prefixes`  | A page is listed when its path starts with one of these. Default `["/"]`.                                                  |
| `exclude_prefixes`  | A page whose path starts with one of these is not listed. Default none.                                                    |
| `max_pages`         | The pages one listing names at most, 1 to 50,000. Required.                                                                |
| `max_page_bytes`    | The bytes read of one page, 1 to 4,000,000. Required.                                                                      |
| `delay_ms`          | The wait before each request after a turn's first, 200 to 60,000 milliseconds. Default 200.                                |
| `path_tag_segments` | The leading path segments [a page is tagged with](#search-one-section-of-the-site), 0 to 3. Default 0, which sends no tag. |

Every path starts with one `/`. An unknown key, a value outside its range and a missing
bound stop the process when it starts, as for any profile its reader does not admit.

Print the profile's digest as in step 1, then assign the source with one item, the
origin, which is the name a person reads in Loom. The reader asks the profile's origin,
never the item:

```bash
loom knowledge source assign --namespace team-docs --name product-docs \
  --worker-subject sa:docs-sync --reader sitemap --ref docs --generation 1 \
  --profile-digest <the digest> --selection listed --item https://docs.example.com
```

### What a turn does

- **It lists the sitemap.** The reader reads `/robots.txt`, then the file at
  `sitemap_path`. A sitemap index is followed one level. Each `<loc>` is one document
  when it is on the profile's origin, under an include prefix and no exclude prefix,
  and left to the reader by `robots.txt`. The document's id is the URL's path and query,
  its link is the URL, and its revision is its `<lastmod>`.
- **It reads what changed.** A page whose copy has the listed `<lastmod>` is not
  requested. Any other page is fetched with one GET, converted to Markdown text and
  uploaded as `text/markdown`, with the tags `path_tag_segments` asks for. The title is
  the page's `<title>`. The text is that of `<main>`, of the `<article>` elements in a
  page without `<main>`, and of the body otherwise, without scripts, styles,
  navigation, page headers and footers, asides and forms. Headings, lists, code blocks,
  table rows and link texts are kept. A page without a `<lastmod>`, or with one that is
  not a date, is fetched every turn and uploaded when the SHA-256 of its text changed.
- **It retires what the site removed.** A copy is retired when its page answers 404 or
  410 while the sitemap answers before and after that answer, or when a sitemap that
  one turn read whole no longer names the page. A sitemap file that answered an error,
  ended before its last tag, was cut at a bound or names no page is not read whole, and
  neither is a listing that reached `max_pages` or took more than one turn. A turn
  reads 50 files of a sitemap index at most, so an index of more files is never read
  whole: a page it no longer names keeps its copy, and a copy is retired only when a
  page the index still names answers 404 or 410. A fetch that failed retires nothing.

The first import uploads `documents_per_turn` pages a turn and goes on from the
checkpoint, which holds a position in the sitemap and no address or text. Each turn
asks Loom only for the copies of the pages it lists, so a turn sends the same calls at
the start of an import and at its end. The import is paced by the namespace's write
rate, one upload every two seconds at the default: about 43,000 uploads a day, so
50,000 pages, the most a profile lists, take a little over a day.

A sitemap source is listed whole each turn. Assigned as above, without
`changed_since`, it is due once every
`LOOM_KNOWLEDGE_SOURCE_SYNC_FULL_INTERVAL_SECONDS` (a day at the default). To copy a
change sooner, call `knowledge.source.sync_now` from the job that deploys the site.

### Search one section of the site

A site's sections are its paths: `/guide/...`, `/reference/...`. With
`path_tag_segments` set to 1, 2 or 3, a page's upload carries one tag for each of that
many leading segments of its path, `path:<segment>`:

| Page                       | `path_tag_segments: 1` | `path_tag_segments: 2`       |
| -------------------------- | ---------------------- | ---------------------------- |
| `/guide/install/linux`     | `path:guide`           | `path:guide`, `path:install` |
| `/Reference/api?version=2` | `path:reference`       | `path:reference`, `path:api` |
| `/changelog`               | `path:changelog`       | `path:changelog`             |
| `/`, the site's root       | none                   | none                         |

- A segment is tagged as the URL writes it, percent-encoding included, in lower case.
  The query is no segment, and two segments of one name give one tag.
- A segment over 59 characters is left out, because a tag holds 64 characters at most.
  The page is uploaded with its other tags.
- A copy keeps the tags of its last upload. A page whose revision did not change is
  not uploaded again, in a full listing too, so it takes its tags with its next change.
  On a source that already holds copies, a `path:` filter finds only the pages uploaded
  since the option was set.

The tags filter a search and the library as any document tag does:

```bash
loom call knowledge.search --namespace team-docs query="rotate a token" \
  tags:='["path:reference"]'
```

`path_tag_segments` is part of the profile's digest, as every key is: set or change it,
print the digest again and assign each source with the digest `--check` prints.

### The reader's network rules

These hold for every profile. No profile key, setting or environment variable relaxes
one, and a test in `source_worker/tests/test_sitemap_reader.py` fails for each when it
does not hold.

- **One origin.** Every request goes to the profile's `https` origin. A `<loc>` on
  another host, scheme or port is not listed, and a path that names another host or
  holds a `..` segment is refused before a request. No redirect is followed: a page
  that redirects is counted as unconverted.
- **One public address a turn.** The origin's name is resolved once a turn, every
  request of the turn goes to that address, and the certificate is verified for the
  origin's name. An origin with a private, loopback or link-local address is not asked:
  the turn ends `failed` with `upstream_unavailable`.
- **One request at a time.** The next request waits `delay_ms`, and no profile sets
  less than 200.
- **Bounded reads.** A page is read up to `max_page_bytes`, `robots.txt` up to 500 KiB,
  and a sitemap file up to 50 MiB and 50,000 entries. The reader stops at the bound: a
  longer page is not copied, and a longer sitemap file is not read whole. A turn reads
  50 files of a sitemap index at most, and the next turn goes on from the checkpoint.
  A compressed answer is refused, so each bound counts the bytes that are parsed.
- **No declarations in XML.** A sitemap with a document type declaration or an entity
  declaration ends the turn at the declaration, before the parser reads what it
  declares.
- **`robots.txt` is honoured.** The reader follows the group that names
  `loom-source-worker`, even one that sets no rule, or the `*` group when none does.
  The longest matching `Allow` or `Disallow` decides, with `*` and a closing `$` read
  as wildcards. A page the rules disallow is neither listed nor fetched, and a sitemap
  file they disallow is not requested: a disallowed `sitemap_path` ends the turn, and
  a disallowed file of a sitemap index is left unread. A `robots.txt` that answers a
  4xx status other than 429 sets no rule; one that fails, redirects or is over its
  bound ends the turn.
- **No identity.** A request carries `User-Agent: loom-source-worker`, and no
  credential and no cookie.

### What the reader does not read

- A page the sitemap does not name. The reader follows no link.
- A page behind a sign-in. The reader sends no credential and follows no redirect to a
  sign-in page.
- A PDF, or any other answer that is not `text/html`.
- A page whose `Content-Type` header names a character set other than UTF-8, US-ASCII,
  ISO-8859-1 or Windows-1252. A page whose header names none is read as UTF-8, whatever
  its `<meta charset>` says.
- A compressed sitemap file such as `sitemap.xml.gz`, a sitemap file on another origin,
  a sitemap file `robots.txt` disallows, and a sitemap index below the first. A listing
  that leaves a file unread retires nothing.

### What ends a turn and what is counted

| At the origin                                                                    | Result                                                          |
| -------------------------------------------------------------------------------- | --------------------------------------------------------------- |
| 429, or 503 with `Retry-After`                                                   | The turn ends `failed` with `rate_limited`.                     |
| 500 from `robots.txt` or a sitemap file, another 5xx, or a connection that fails | The turn ends `failed` with `upstream_unavailable`.             |
| No sitemap at `sitemap_path`                                                     | Every turn ends `failed` with `upstream_unavailable`.           |
| A `sitemap_path` that `robots.txt` disallows                                     | Every turn ends `failed` with `protocol`.                       |
| A page that answers 500, redirects or is not `text/html`                         | The page is counted in `sync.unconverted` and the turn goes on. |
| A page over `max_page_bytes`                                                     | The page is counted in `sync.unconverted_reasons.too_large`.    |
| A file of a sitemap index that is not found                                      | The other files are listed, and the listing retires nothing.    |

A turn that failed retires no copy. It is retried from the committed checkpoint, after
six hours at the default full-listing interval.

## Related

- [Document sources: a source a worker syncs for an agent](../architecture/document-sources.md#a-source-a-worker-syncs-for-an-agent)
- [Document source worker boundary: the sync worker](../architecture/mcp-source-worker-boundary.md#the-sync-worker)
- [A document worker beside an account host](document-worker-beside-a-host.md)
