---
description: Read what a memory key held at an earlier record time or about a date in the world, with a verdict and a statement of what the answer covers.
seo:
  title: Read agent memory at a past time
---

# Past-time reads

`memory.get`, `memory.get_by_id`, `memory.bulk_get` and `memory.list` answer for another
time when the request carries a time field. The answer comes from the key's version
history, not from today's row, and says two things a plain read does not: a `verdict`
for the key and a `coverage` block for the answer as a whole. `memory.search`,
`search.query` and `memory.ask` take the same time fields and search what was recorded
then ([search and ask](#search-and-ask)). `skill.get` and `namespace.guide_get` take
`known_as_of` and answer the revision in force then
([skills and guides](#skills-and-guides)).

A request with no time field is today's read. Its answer has none of the fields on this
page.

## The two clocks

| Field         | Clock       | Question it asks                                                  |
| ------------- | ----------- | ----------------------------------------------------------------- |
| `known_as_of` | Record time | What would a read at that instant have returned?                  |
| `as_of`       | World time  | What does memory say held on that date?                           |
| `version`     | Record time | The revision with exactly this version stamp (`memory.get` only). |

`known_as_of` counts the versions written at or before the instant and returns the newest.
`as_of` reads what is held now and returns the version whose content held on the date:
its stated `valid_at` when it has one, else the event date it carries, else the time of
the key's first write, each stand-in only when it is before the version's `valid_to`. A
version with no stated start whose event date and first write fall on or after its
`valid_to` held from an unknown time until that end, with a null `valid_from`: it reads
as a version stated to hold from the earliest time, so it answers at any date before
its end. Send both to ask what Loom believed at `known_as_of` about the date `as_of`.
`version` cannot be combined with either. `stated_dates_only: true` makes an `as_of` read
count only versions with a stated `valid_at`.

| The request carries                          | The answer                                                               |
| -------------------------------------------- | ------------------------------------------------------------------------ |
| No time field                                | Today's read, with none of the fields on this page.                      |
| `known_as_of`                                | What a read with no time field returned at that record time.             |
| `as_of`                                      | What is held now about that world time.                                  |
| `known_as_of` and `as_of`                    | What was held at that record time about that world time.                 |
| `as_of` with `as_of_basis: "knowledge_time"` | As `known_as_of` with the same instant (`memory.search`, `memory.ask`).  |
| `known_as_of` with that basis                | Refused with `AS_OF_AMBIGUOUS`: the request names the record time twice. |
| `version` on `memory.get`                    | That one revision of the key, whatever was written after it.             |

A record time later than now by more than the 60-second clock margin is refused
(`KNOWN_AS_OF_IN_FUTURE`). A world time in the future is allowed: it asks what is held
about that date.

The rule, for one key: the versions stamped at or before the record time count, and a
retirement counts once it happened. The versions above the key's last delete among them
are read, and the newest of those is the head at that record time. With no world time
the head answers, or `ended` when it had expired by then, or its validity had ended and
the op's read with no time field hides such a head.
With a world time the versions are walked from the newest: a bounded correction
answers inside its span, a version that starts after the date is passed over, and the
first version that had started by the date decides, with `ended` when its `valid_to`
is at or before the date. The state of the deciding version then sets the verdict
(below).

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/memory.get" \
  -H "Authorization: Bearer $LOOM_TOKEN" -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"local","agent":"bot","memory_key":"customer/4812/plan",
       "known_as_of":"<YYYY-MM-DD>T09:00:00Z"}'
```

## Verdicts

Every answer for another time carries `verdict`. Only `value` and `redacted` set
`found: true`.

| Verdict                 | Meaning                                                                                    |
| ----------------------- | ------------------------------------------------------------------------------------------ |
| `value`                 | A version answers. Its text, writer, source class and version are those of that version.   |
| `no_recorded_assertion` | No version of the key answers at the instants asked.                                       |
| `not_retained`          | The retention window removed what would answer.                                            |
| `withdrawn`             | The version that held on the date is no longer served; `status` names why.                 |
| `ended`                 | The version's stated validity ended before the date, or it had expired by the record time. |
| `redacted`              | The version is redacted. The answer is its marker (`redacted_at`, `redaction_reason`).     |
| `pending`               | The answer can still change: a write at or below the record time may not have landed yet.  |

A read by key with `known_as_of` and no `as_of` judges no version by its status: a key
whose newest version at the record time is a rejected one answers `value`, with that
version's text and `status: rejected`.

A `value` answer also carries:

| Field           | Meaning                                                                                                                     |
| --------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `recorded_at`   | When the version was written.                                                                                               |
| `superseded_at` | When the next version of the key took its place, a judged retirement when it took effect; null when it is the newest.       |
| `since`         | `current` when the key still holds this content, `changed` when it does not, `deleted` when the key has been deleted since. |
| `valid_from`    | The date the version holds from; null when it held from an unknown time until its `valid_to`.                               |
| `valid_basis`   | Where `valid_from` comes from: `stated`, `anchor` (the event date) or `first_write`; with no `valid_from`, where it would.  |
| `withheld`      | `refused` when the text matches a deletion: the answer names the version and omits its text.                                |

With `fields` on `memory.get` or `memory.bulk_get`, an answer for another time keeps
`verdict`, `since`, `withheld` and `coverage` beside the fields named, so a text that is
withheld, or whose key was deleted since, still says so.

## Corrections of a past period

`memory.amend` records what a key held during a period that is over, without changing
its current text ([amend or update](./writing.md#amend-or-update)). It takes the key,
`valid_from`, `valid_to` and the corrected `value`, with an optional `reason`,
`source_trace` and `if_match_sha256`. The corrected text
is a version of the key that answers only for world times inside its span
`[valid_from, valid_to)`, from the record time of the correction onward. A read as
recorded before the correction answers what was held then. A span that is empty, that
ends after now or that ends after the memory's own `valid_to` is refused with a 422
`VALIDATION_FAILED`.

A key is set to A, stated as valid from 1 January and recorded on 10 January. On 20
January the span 5 to 15 January is amended to B:

| About (`as_of`) | As recorded on (`known_as_of`) | Answer                  |
| --------------- | ------------------------------ | ----------------------- |
| 7 January       | 9 January                      | `no_recorded_assertion` |
| 7 January       | 12 January                     | A                       |
| 7 January       | 21 January                     | B                       |
| 3 January       | 21 January                     | A                       |
| 17 January      | 21 January                     | A                       |

When the span ends after the current text's start, or the current text held from an
unknown time until its end, that start moves to the end of the span: here the current
text states `valid_at` 15 January after the amend, and the version recorded on 10
January still answers for the dates before the span. A span that ends at or before the
current text's start leaves it alone. Current text above a correction that holds from
before the span's end, as an older build may have written it, answers from the span's
end. A second correction inside the first answers for its own
span, and the first answers around it. A redacted correction answers `redacted`, and an
erasure that reaches the key removes its corrections with it.

A plain `memory.set` is not a correction. Had B been written over A with `memory.set`,
stated as valid from 5 to 15 January, a read about 17 January would answer `ended`, not
A: a version that ended never lets an older one resume after it.

## Coverage

`coverage` says what the answer rests on. `memory.bulk_get` returns one block for the whole
call and a `verdict` for each key; `missing` lists the keys with `found: false`. The block is
the shared coverage model of the [read envelope](../../reference/read-envelope.md#coverage)
with its past-time fields set.

| Field            | Meaning                                                                                                                                                                                                |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `clock`          | `record`, `world`, or `both` when the request named both times.                                                                                                                                        |
| `known_as_of`    | The record time read. `record_defaulted: true` when the request named none.                                                                                                                            |
| `as_of`          | The world time asked about, or null.                                                                                                                                                                   |
| `namespace`      | The one namespace read.                                                                                                                                                                                |
| `complete`       | True exactly when `gaps` is empty.                                                                                                                                                                     |
| `gaps`           | What the answer leaves out, each with its `kind`, a `reason` and, when counted, a `count`.                                                                                                             |
| `kinds`          | Each kind with its `level`, a `reason` when the level is not `exact`, and `retained_from` when the server reports it (below).                                                                          |
| `todays`         | What in the answer is read as of now whatever the instant asked.                                                                                                                                       |
| `precision`      | `record_clock` (`server_stamp_ns`), `tolerance_s` (the clock margin between servers), `settle_s` (the settle window), `documents_s` (the second a document's retirement is recorded to) and `settled`. |
| `retention_days` | The retention window in force on the namespace's memory, or null.                                                                                                                                      |
| `valid_basis`    | On an `as_of` read, how many answers rest on each basis: `stated`, `anchor`, `first_write`.                                                                                                            |
| `summary`        | One sentence that states the above. The MCP result's text starts with it.                                                                                                                              |

A kind is one of `memory`, `shared`, `documents`, `skills`, `guides`, `receipts`,
`graph`, `conversations`, `code` and `tracker`, at one of four levels: `exact` (the
content held then), `identified` (the items held then, with some of today's content),
`today_only` (today's state) and `none` (the op does not read the kind). A kind the op
does not read is listed at `none` with a reason and is not a gap.

`todays` names `access` on every answer; `ranking` and `vectors` on a search; `title`,
`description` and `tags` on a document; `state` on a skill; `graph` on a graph read.
Naming them does not make an answer incomplete. A provider fallback named in `degraded`
does: a search whose query could not be embedded lists `cut`.

| Gap reason                | When it is listed                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          | What a caller does                                                                                                                                                                                                                                                                                                                                                                                                       |
| ------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `before_retained_history` | The record time is older than the oldest version of the namespace the caller may read.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     | Ask about a time at or after `retained_from`.                                                                                                                                                                                                                                                                                                                                                                            |
| `retention_window`        | A key answered `not_retained`, or the namespace is older than its retention window, so keys may have left.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 | Nothing: the versions were removed with their keys.                                                                                                                                                                                                                                                                                                                                                                      |
| `not_recorded`            | History of this kind, or of an item in the answer, was never recorded: a document restored with no recorded delete time, a run's served item with no retained revision.                                                                                                                                                                                                                                                                                                                                                                                                                                                    | Treat the item as unknown for that time.                                                                                                                                                                                                                                                                                                                                                                                 |
| `pending`                 | The record time is inside the settle window, or a key's history is behind its row.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         | Ask again once the [settle window](#consistency) has passed.                                                                                                                                                                                                                                                                                                                                                             |
| `cut`                     | No version one read counted decides, and under one name the key holds as many versions the caller may read at or below the record time as one read counts, or as many versions as one read returns. On a search, candidates ran out or one leg answered alone.                                                                                                                                                                                                                                                                                                                                                             | Read the key by `version`, page `memory.history`, or narrow the search.                                                                                                                                                                                                                                                                                                                                                  |
| `date_not_stated`         | On an `as_of` read, `count` answers rest on a date the writer did not state.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | Send `stated_dates_only` to leave them out.                                                                                                                                                                                                                                                                                                                                                                              |
| `below_precision`         | On a list, `count` keys hold two stored rows of one version that differ, so the page rests on either.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      | Read the key by its key.                                                                                                                                                                                                                                                                                                                                                                                                 |
| `todays`                  | Today's state stands in for part of the content: a graph read, or a document's passages of an earlier ingestion.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           | Read the answer as today's where `todays` and the kind's level say so.                                                                                                                                                                                                                                                                                                                                                   |
| `access_unchecked`        | The caller's access to the items of the gap's kind could not be checked, so none of them is listed. On `run.reliance` these are the memory items, documents and skills of the run's receipts and the keys of its report ([runs](../runs.md#what-is-not-listed)); on `run.list` with `served_key`, the item, so none of its receipts was read and no run is listed, as for a memory key while your labels may hide a row of the namespace ([runs](../runs.md#the-runs-an-item-was-served-to)). `degraded` names `stored_keys_unread` when a failed wait, a slow judgment, a bound or the key-row ceiling stopped the check. | On `run.reliance`: ask again after a wait or a slow judgment; past a bound or the key-row ceiling, name fewer namespaces or `keys`. On `run.list`: ask again after a wait or a slow judgment; past the key-row ceiling, nothing: the key's label read answers more rows than its ceiling, and asking again answers the same; for a memory key while your labels may hide a row, ask with a token whose labels hide none. |

Every coverage sentence ends with the same two sentences: "Content removed on request
or by a retention window is not returned. Access is checked as of now."

One read counts a key's newest 256 versions at or below the record time that the caller
may read under each name it is held under (the namespace or its derived shadow), and
reads with them the versions it may not read among them, at most 512 versions under a
name in all: where the caller may read fewer than 256, it reads every version it may not
read too, up to 512. `cut` is listed for a key whose read under one name holds 256
versions the caller may read or reaches 512 versions, on a read by key and on a list
alike, and only when none of the versions read decides it. A version the caller may not
read takes none of the 256 places, so short of 512 versions it keeps no version the
caller may read out of a read and changes no `cut`, though one that decides still answers
as a key that never existed. It comes without its value and the columns drawn from it. The
512 versions hold the newest 256 under the name whatever the caller may read, so the
version that decides among those is always read, and a key the caller may read no version
of answers as one that never existed. A key whose every version counted at the record
time is one the caller may not read, and which a read about a world time passes over for
its start, under a head the caller reads, answers as one with no version counted there
(`pending`, a `cut` list, `not_retained` or `no_recorded_assertion`), as the namespace
without them does. Only a name with fewer than 256 versions the caller
may read among its newest 512 depends on the versions it may not read: it is `cut` when
none of them decides, and a version it serves with no version the caller may read below it
among them reports `status_dated: false`, as a read of the newest 256 whatever the caller
may read answers. One case answers otherwise than that read, and as the rule gives: about
a world time, a bounded correction the caller may read below the newest 256 versions,
whose span lies after that time, moves the start of the version above it past the world
time, and that read never reaches the correction. Where the caller may read that version,
the key can answer `cut` where that read serves it with `status_dated: false`; where it
may not, that version no longer decides, so a version below it can be served where that
read answers as for a key that never existed. On a read by key, a list's walk and a read
of named versions, a version a consolidation wrote that the caller may not read counts
only when it is among the 256 newest at the record time under its name: only then does it
drop the key while a user erasure is unfinished. The statements with which a list names
and counts its keys drop a key for such a version at any depth while a user erasure is
unfinished, and a search leaves the key out for one at any depth at or before the record
time, as the set it ranks judges it ([search and ask](#search-and-ask), [reading labelled
rows](../../architecture/labels.md#reading-labelled-rows)). A read of named versions
reads each version once, however many of the versions asked it lies under.

A gap of a list carries `count`, the number of the page's keys it applies to. A list
counts a key under `below_precision` when the two rows differ in status, delete stamp
or content hash, of the rows the caller's labels let it read. A list with `known_as_of`
and no `as_of` also counts a key whose two rows differ in what a filter of the request
tests: `memory_type`, `tags`, `source_trace` or `pinned_only`. The key is then judged
as a read of it is, never by either row alone.

`retained_from` is the time of the oldest version of the namespace the caller may read.
A version its labels leave out, a version of the derived shadow kept for another person
or a row carrying a removal the caller does not hold, starts no history: the answer is
the one a namespace without that version gives. Computing it reads the namespace's whole
version range, so a read of content reports it only with
`LOOM_PAST_TIME_RETAINED_FROM=true`; by default it is null and the read only checks
whether the history reaches the record time, which decides `before_retained_history`
either way. `namespace.history_coverage` always reports it
([what can be answered](#what-can-be-answered)). A read that found a version it may read
of a key it asked for skips the check. Otherwise the check reads the namespace's versions
in key order up to the first key that held one the caller may read by the record time,
and when none did, up to the first key that held one the caller may read at all. For a
caller who may read most of the namespace that is one granule for a recent time, and up
to the versions written by the record time for a time near the start of its history. For
a caller who may not read most of it, such as one who lacks a removal most rows carry,
the check passes over those rows: with nine keys in ten under such a removal, a time
before its readable history read 1.1 million of 4 million versions in two statements
taking 156 ms, where one granule answers a caller who may read them.

## What a past-time read never returns

A read of the past serves nothing its writer removed since.

- **A key with no row today.** An erasure, or the retention window, removes the row; its
  versions are not served. The key answers as one that never existed.
- **A key an erasure may reach.** While an erasure of the namespace, of a namespace list
  that names it or of the key's user is unfinished, the key answers as one that never
  existed. So does a key the decision extractor wrote while an erasure of a person's
  words whose decisions reach the namespace is unfinished, and a key an erasure stamped
  deleted in place.
- **A key past the retention window.** It answers `not_retained` until a merge removes
  its row, after which it answers as a key with no row today. Under a window a key
  leaves at its own expiry or one window after its first write, whichever is earlier.
  A key deleted and written again serves no version of the earlier life once that life
  is one window old.
- **A `high` key past its expiry.** With no retention window in force, a key labelled
  `high` in any version whose row is past its expiry answers as one that never existed.
  Under a window it answers `not_retained`, as any key past its expiry does.
- **A redacted version.** It answers with its marker, never with the text of the version
  before or after it. An expiry that anonymized a key redacts every earlier version.
- **A deleted text.** A version whose text matches a deletion the same user asked for
  answers `withheld: refused` with no text. The deleted key's own versions stay readable
  by `version` and say `since: deleted`.
- **A `high` value the caller excludes.** A key labelled `high` in any version is treated
  as `high` for every version: the answer's `sensitivity` is `high`, the read leaves a
  `memory.sensitive_read` audit row, and `omit_high_value` on `memory.get_by_id` omits
  the text.

A key that never existed, a key of another namespace or user, and a key dropped for one of
the first two reasons, or as a `high` key past its expiry under no window, answer alike,
coverage included. `memory.history` applies the same rules: it lists a revision, a delete
aside, only where a read of that version would serve it or answer with its marker. A key
can hold a row today in the namespace and one in its derived shadow ([reading a
shadow](../../architecture/labels.md#reading-a-shadow)): the rules judge the row a read
with no time field serves, a live row before one deleted or past its expiry and a served
row before a newer one, under either memory authority. Where the history lacks the row of
the other name, and that row was first written by the end of the [settle
window](#consistency) after the time asked, the answer adds `pending` to the version it
serves: the missing row may be the one a read then served. The key is one row across the
two names: a `high` version and an expiry that anonymized the key count under both names
where the caller may read the row of the name that holds them, and a row it may not read
under one name, such as another writer's own row, changes no answer. A delete under one
name deletes the key only where the other name's version then, of those the caller may
read, was none or a delete, as a read with no time field then found none in a namespace
without the versions the caller may not read, wherever such a version sits: a person's
delete of their own kept version leaves them the shared one, and the tombstone a labelled
rewrite leaves on the version it moved away from leaves the key to the row it wrote. After
such a delete a read by key and a list serve the other name's version, `since` says
`deleted` only past a delete that ended the key, a search keeps the key, and
`memory.changes` reads the change to the other name's version as `revised` or `retired`,
dated no earlier than when that version last began to be served, not as `restored`; a
change window that starts past such a delete where the other name's version is one the
caller may not read takes that version as no version, as every bound of a change does, and
counts the change as `restored`. A search leaves out a name whose newest version the
caller may not read, as a read by key does, except where that version is another person's
kept version, which the search does not read: a match on that name's version below it is
served, as a read by key serves it, under either memory authority. A version is placed at
the time it counts from: a judged retirement at the time it took effect, so
`superseded_at`, a change's time and a run's revisions date it then, and one that a newer
version of its name the caller may read overtook before then never takes the key. One
exception fails closed by design: a version the caller may not read below a row it may
read under the same name still counts toward the key's `high` and the expiry's anonymize,
except another person's kept version, which the reads leave out first, so it counts toward
neither.

A version the caller's labels leave out sets none of `since`, `superseded_at` and
`status_dated`, under its own name or the other: they are read from the versions the
caller may read. Nor does such a version above them make the history current for a row the
caller reads today whose version has not reached the history: the key answers `pending`,
and `memory.history` lists none of its versions, as where the hidden version was never
written. A hidden version first written before the time asked does not make a key with no
version then answer `not_retained`, and a hidden bounded correction does not move the
start of the version above it. A hidden version that decides the time asked still answers
as a key that never existed.

A row drawn from documents read through their own access lists ([which reads serve
per-item content](../../architecture/access-lists.md#which-reads-serve-per-item-content))
is served at another time as today under `include_per_item: true`, and under `false`
never. Under `"own"`, a list, a read by key and a search at another time serve the ones
the caller wrote, as today's reads do: each version is judged by its own writer.

`memory.get_by_id` finds the id's namespace as a read with no time field does, so it
leaves a soft-deleted namespace out: an id only such a namespace holds answers as one
that never existed, and `memory.get` with the namespace and key reads it
([snapshots](./history-and-provenance.md#snapshots-namespacesnapshot-and-namespacerestore)).

## Lists

`memory.list` with `known_as_of`, `as_of` or both lists what the scope held then. Each
entry passes the guards a read of its key passes and carries a `verdict` (`value` or
`redacted`) with the fields of a `value` answer, and `actor`, `source_class` and
`valid_to` of the version served. The scope fields and `prefix`, `memory_type`, `tags`,
`tags_every`, `source_trace`, `pinned_only`, `conflicted_only`, `include_duplicates`,
`include_superseded`, `include_proposed`, `fields` and `preview_chars` apply as on
today's list, to the version each entry serves. An entry whose text is redacted or
withheld is a marker with no text, and a key labelled `high` in any version is listed
with no value, hash or entities.

The list serves what today's list served then: a version past its `expires_at` is
listed until the expiry sweep's version, and `include_superseded` and `include_proposed`
list those statuses about a world time, where `memory.get` at the same time answers
`ended` or `withdrawn`.

```bash
curl -s -X POST "$LOOM_BASE_URL/v1/memory.list" \
  -H "Authorization: Bearer $LOOM_TOKEN" -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"local","agent":"*","user_id":"*","session_id":"*",
       "prefix":"customer/","known_as_of":"<YYYY-MM-DD>T09:00:00Z","limit":100}'
```

Entries come in key order: `agent`, `user_id`, `session_id`, then `memory_key`. While
more keys follow, the answer carries `next_cursor` and `truncated: true`; send the same
request with `cursor` set to it for the next page. The cursor holds a position and the
record time the first page read, so every page of one list reads one instant, on any
server, whatever is written between the pages. The position is the last key the page
covers, sealed with the deployment's secret, so a cursor names no key. It reads back
only with the scope, time fields and filters it was issued for; any other request with
it is a `VALIDATION_FAILED`. A cursor does not outlive the secret it was sealed with:
after the deployment's sealing secret is replaced, a cursor issued before is a
`VALIDATION_FAILED` and the list is started again. A list with `as_of` and no
`known_as_of` reads the record time of its first page on every later page, and each
later page answers as the first did: `record_defaulted: true` and settled. A record
time the request names inside the settle window carries the `pending` gap on every
page read inside that window.

A key that [a read of the past never returns](#what-a-past-time-read-never-returns)
takes no place on a page. The answer for a scope that holds a dropped key is the answer
for the same scope without it: the entries, the counts, the coverage, whether
`next_cursor` is present, and every later page.

A key the world time, `stated_dates_only` or a filter leaves out is not listed, and one
page judges at most 1,000 such keys. A page holds `limit` entries while more follow,
except when it ends at that bound: it then holds the entries it found, which may be
none, with `truncated: true` and a `next_cursor`. Follow the cursor until the answer has
none.

The list reads the scope's version history after the cursor to name a page's keys, so
the cost of a page grows with the versions the scope holds after the cursor, not with
`limit`. A scope with more
version rows than the server's limit on a caller-shaped read
([`LOOM_CH_CALLER_SHAPED_MAX_ROWS_TO_READ`](../../reference/configuration.md)) is refused
with a 422 as its read starts, on ClickHouse's count of the rows the statement would
read: the statement stops at its first block and the scope is not read. The message
says to narrow it with a prefix, an agent, a user or a session.

The statement that names the keys names one only when, under some name the key is held
under (the namespace or its derived shadow), the caller's labels let it read a version
that may decide at the time asked. With `known_as_of` alone that is the newest version
under that name then. With `as_of` it is that version too when it starts by the world
time; otherwise, and for any world time before 1970, any live version not below that
name's last delete counts. It reads the versions a read of the key reads, so another
person's kept version is none of them: it decides nothing, and under a tag filter that
names a people tag its `high` leaves no key out. A key it leaves out costs a page no
statement, as in a namespace that never held it, though the statement's rows and bytes
read still include its versions. A key whose versions are all hidden from the caller, with
a readable newest version the history lacks, adds a `pending` gap, as it does where those
versions were never written. So does a key the statement leaves out for a hidden version
that decides then under one name, which its readable versions there alone would have
named, where no other name names the key, when the row a read of the key serves today (of
the key's rows the caller reads, under any name, a deleted one too) is above every version
of the key under its name the caller may read, whenever that row was first written; it
counts under `retention_window` instead when the retention window removes that row. Where
a read serves that row, the key counts by the name whose answer the list picks, as it
judges a key it names: a name where the list serves the version the caller may read that
decides at the time asked first, then one it does not answer as never held, as a hidden
version deciding under a row a read serves makes it, then the one with the newer version
the caller may read at that time, which under a row a read serves is the version that
decides there where the caller may read it. The key counts under `retention_window` when
the window removes that name's row, and under `pending` when that row is above every
version of the key under that name the caller may read; otherwise it adds `pending` when
another name's row is above every version of the key under that name the caller may read
and was first written by the end of the settle window after the time asked. Each such key
counts once. A namespace without the hidden versions counts the key the same, except in
the shapes listed under [reading labelled
rows](../../architecture/labels.md#reading-labelled-rows). Two more shapes differ. Where a
hidden version decides under the name whose row a read serves, that namespace answers by
the version the caller may read there. While a user erasure is unfinished and a
consolidation wrote a hidden version of the key at or below the time asked, a read by key
drops the key, and so does the list when a hidden version decides, where that namespace
counts the key; a key whose versions are all hidden still adds `pending`. A read of the
key by its key answers as the key counts, except in those shapes and where its rule finds
another version than the list's under a name: it hides a version past its expiry, and
serves every status about the record alone and the live ones about a world time, where the
list serves its own statuses on both clocks and tests no expiry. With `known_as_of` alone
and a tag filter that names a people tag, the count of such a key follows the statement,
which names no key with a `high` version under such a filter: a key with a `high` version,
hidden or not, but for another person's kept version, counts in no gap, though a read of
it by its key, which takes no tag filter, can answer `pending`, and where that `high`
version is hidden, a namespace without it names the key and counts it. The other counts
that can still differ from that namespace's are listed under [reading labelled
rows](../../architecture/labels.md#reading-labelled-rows). The statement also leaves out
the keys of a user whose erasure is unfinished. It matches the user id as the erasure
spells it: a key of that user under another spelling of the id, and a key with a
version a consolidation wrote, are named and then dropped after their versions are read. A
key whose row an erasure removed or stamped deleted is known only by its head, which is
read after the keys are named. When the keys named first leave a page short, the list
names the keys that follow, 4,096 at a time, and reads their heads in runs of four times
the last run. It reads the versions of the keys the page still needs, and of four times
the keys the last read left unlisted, up to the keys the page may still judge. A request
that cannot find its page in time fails as any request does.

A key whose row is stored while the history holds no version of it under the row's name,
as a write cut off between the two leaves it, is named by no page unless the history holds
a version of it under the other name: the keys are named from the history. One more
statement reads the rows of the keys the page covers that the history holds no version of
the caller may read under the row's name, at most 1,000 of them, and the page lists
`pending` with their number, so `complete` is false. A read of such a key by its key
answers `pending`. A key the page named from the other name's history, and one it named
and dropped, is not counted there again: it answers as a read of it by its key does. Where
the row the history lacks is the one served today, the key answers `pending`; where the
other name's row is, the page lists that name's version, and counts it `pending` too when
the row the history lacks was first written by the end of the settle window after the time
asked. The statement reads the rows and the version rows between the page's cursor and its
last key, and from the cursor to the end of the scope on the page that ends the list. Its
rows and its version rows count together against the limit on a caller-shaped read, so the
page that ends a list is refused with the same 422 when the two together pass the limit.
For a caller whose labels read label columns, it also finds the keys left out for a hidden
version: it groups by name and key only the keys that hold a version the caller may not
read, other than another person's kept version, counted at the time asked, which it finds
in the version rows written by the settle window after that time. The heads of those keys
and the rows with no readable version share the 1,000 rows in key order, with the rest of
the last key's heads: the keys past them count in neither `pending` nor
`retention_window`, so a page with many rows the window removes can leave out keys it
would count as `pending`. It then reads the version rows up to three times and the heads
twice, and those rows count against the same limit: over N keys of V versions each it
reads up to N(2 + 3V) rows, where the statement without that search reads N(1 + V). Where
the range holds at most 10,000 such keys, the grouping reads only their granules, and with
none it reads N(1 + 2V) rows. With many versions a key the limits on rows
(`LOOM_CH_CALLER_SHAPED_MAX_ROWS_TO_READ`) and on time
(`LOOM_CH_CALLER_SHAPED_MAX_EXECUTION_S`) bind at about the same size. On clickhouse-local
over 50,000 keys of 100 versions each it read 12.0 million rows in 0.9 seconds with one
key in ten hidden, and 10.1 million rows in 0.7 seconds with none, where the statement
without that search read 5.1 million rows in 0.5 to 0.7 seconds. Under the defaults of 500
million rows and 30 seconds the page that ends a list is then refused at about 1.7 million
keys of 100 versions with one key in ten hidden, by either limit (500 million / (2 + 3V)
keys by rows), and at about 2.1 million with none, by time, where the statement without
that search reaches the limit on time at about 2.1 to 2.9 million keys, before its limit
on rows at about 4.95 million. Over the whole scope of 3,000,000 keys with four versions
each, first written over 100 days, one key in ten with a newest version the caller may not
read above versions it may, and each key's head a version above its history, at a time
when a tenth of the keys were written, it read 33.1 million rows and held 457 MB, where
the statement without that search read 15.0 million rows and held 417 MB. At a time after
every key was written it read 42.0 million rows and held 1.0 GB, where the statement
without that search held 414 MB, and the statement that names the keys held 2.0 GB. Where
the history held the versions of those keys alone, so nine heads in ten had no history
row, it held 765 MB at that time, where the statement without that search held 169 MB,
most of it for the grouping of the keys that hold a version the caller may not read: over
that history with no such version it held 215 MB, where the statement without that search
held 164 MB, as the heads the history lacks take only the places of its limit. Where every
key held such a version above versions the caller may read, and each key's head was a
version above its history, at a time after every key was written, the statement joined to
their heads every key but those whose readable versions sit under the other name, one in
seven, and held about half the limit on memory (`LOOM_CH_CALLER_SHAPED_MAX_MEMORY_BYTES`),
as the statement that names the keys does: ClickHouse spills a grouping to disk there
while `max_bytes_ratio_before_external_group_by` keeps its default of 0.5, so that limit
does not refuse it. Over 3,000,000 keys it read 42.0 million rows and held 2.2 GB, where
the statement without that search held 416 MB and the statement that names the keys held
2.1 GB. Over 6,000,000 keys it read 84.0 million rows, held 2.2 GB and ran 18.7 seconds,
where the statement without that search held 419 MB and ran 2.8 seconds and the statement
that names the keys held 2.1 GB and ran 8.1 seconds. Where each of those keys' heads was
its hidden newest version instead, as the history holds it, so no head answered, the
statement still grouped every key and ran longer than the statement that names the keys:
over 3,000,000 keys it held 2.2 GB, and over 6,000,000 keys it held 2.2 GB and ran 16.0
seconds, where that statement ran 8.4 seconds. There the limit on time binds first: at
those times the page that ends such a list reaches its default of 30 seconds at about 10
million keys of four versions, or about 11 million where no head answers, where the
statement that names the keys reaches it at about 20 million. A server or profile that
sets `max_bytes_ratio_before_external_group_by` to 0 turns the spill off, and the page can
then be refused for memory instead. Its cost without labels is measured below.

Under the Postgres memory authority that statement reads ClickHouse's copy of the rows.
A key whose first write is a parked delivery has no row there, so no page lists the key
or counts it as `pending`; a read of that key by its key answers `pending`.

A page answers under one reading of the erasure ledger. A page that reads its keys in
several runs reads the ledger after each run, and when a later run finds an erasure the
runs before it did not, the page is read again from its position. No entry judged
before that erasure is returned, and under an erasure that may reach the namespace the
page is empty with no `next_cursor`, as the first page of such a namespace is. A page
of one run reads the ledger once. A page is read at most three times: while erasures
keep arriving in the org, so that each of the three readings finds one the reading
before it did not, the request fails with a 503 `BACKEND_UNAVAILABLE`; send it again
once the erasures have landed.

Measured on namespaces of keys with ten versions each, written by five agents for
1,000 users, for the first page of 100 of the whole namespace with no filter, over 20
requests one at a time against one ClickHouse server on 8 cores:

| Keys    | Version rows | Rows read naming the keys | Bytes read | Statement time | Request, median | Request, p95 |
| ------- | ------------ | ------------------------- | ---------- | -------------- | --------------- | ------------ |
| 5,000   | 50,000       | 50,000                    | 5.6 MB     | 60 ms          | 0.31 s          | 0.34 s       |
| 150,000 | 1,500,000    | 1,500,000                 | 171.0 MB   | 747 ms         | 1.00 s          | 1.14 s       |
| 250,000 | 2,500,000    | 2,500,000                 | 284.8 MB   | 1,197 ms       | 1.52 s          | 1.78 s       |

The first page of a whole namespace answers inside 1.5 s at p95 up to 150,000 keys and
misses it at 250,000 keys. A page after a cursor reads the rows after its position: half
the rows and about half the statement time from the middle of the namespace. A prefix
that names 100 keys of 100 users answered in 0.63 s at the median and 0.81 s at p95 on
the namespace of 150,000 keys, and in 0.60 s and 0.81 s once each of those users had
deleted a memory.

The statement that reads the rows the history holds no version of is not in the request
times above. On the same namespaces, at the median of five runs:

| Keys    | Range                 | Rows read | Bytes read | Memory  | Statement time |
| ------- | --------------------- | --------- | ---------- | ------- | -------------- |
| 150,000 | The first page of 100 | 1,280     | 35 kB      | 6.5 MB  | 74 ms          |
| 150,000 | The last page of 100  | 1,232     | 33 kB      | 5.8 MB  | 87 ms          |
| 150,000 | The whole scope       | 1,650,896 | 48.7 MB    | 40.1 MB | 456 ms         |
| 250,000 | The first page of 100 | 1,408     | 38 kB      | 6.3 MB  | 99 ms          |
| 250,000 | The last page of 100  | 1,344     | 37 kB      | 5.9 MB  | 101 ms         |
| 250,000 | The whole scope       | 2,750,896 | 82.0 MB    | 42.8 MB | 625 ms         |

A page of 100 reads the rows and the version rows of its own keys. The whole scope is
what a search reads, and a list whose first page holds every key. The statement keeps
the set of the history's keys out of the key condition
(`use_index_for_in_with_subqueries = 0`): built as a key condition, the set makes the
whole scope take 14.0 s at 150,000 keys and 41.7 s at 250,000.

A page behind a run of dropped keys costs more. On the namespace of 5,000 keys, with
the rows of its first 1,000 keys removed, the first page named the scope twice and read
the heads of the run in six statements:

| `limit` | Statements | Rows read | Bytes read | Statement time | Request |
| ------- | ---------- | --------- | ---------- | -------------- | ------- |
| 1       | 13         | 139,832   | 14.5 MB    | 533 ms         | 0.80 s  |
| 100     | 10         | 134,456   | 14.4 MB    | 455 ms         | 0.75 s  |

Leaving out the users under an erasure costs the naming statement a read of the erasure
ledger: 54.7 ms with it against 54.2 ms without, at the median of five runs over the
50,000 version rows of that namespace with no erasure recorded.

A run of keys the fence drops after their versions are read costs more than a run the
head check drops: the page walks the run in reads of 2, 8, 32, 128, 512 and more keys,
and reads the text and the refusal scopes of each read before the fence drops its keys.
With every user of the first 1,000 keys under an unfinished erasure that spells the user
id in another case, the first page of the namespace took:

| Keys    | Keys dropped | `limit` | Statements | Rows read | Bytes read | Statement time | Request |
| ------- | ------------ | ------- | ---------- | --------- | ---------- | -------------- | ------- |
| 5,000   | 1,000        | 1       | 29         | 205,664   | 32.4 MB    | 1,543 ms       | 4.28 s  |
| 5,000   | 1,000        | 100     | 18         | 179,208   | 27.5 MB    | 1,243 ms       | 3.49 s  |
| 150,000 | 1,050        | 1       | 29         | 3,110,432 | 360.8 MB   | 3,497 ms       | 6.38 s  |
| 150,000 | 1,050        | 100     | 18         | 3,081,596 | 356.2 MB   | 2,673 ms       | 4.96 s  |

An erasure that failed stays unfinished, so a list over such a run keeps this cost until
the erasure completes.

A list that lists few of the keys it judges reads the scope in pages of at most 1,000
judged keys, and each page names the scope after its cursor twice (once with
`limit: 1000`). With `as_of` before the first write of every key, so that no key applies,
each page is empty with a cursor until the last:

| Keys    | Pages | First page: statements | Rows read | Statement time | Request | Page, median | The whole list |
| ------- | ----- | ---------------------- | --------- | -------------- | ------- | ------------ | -------------- |
| 5,000   | 5     | 15                     | 140,424   | 1,091 ms       | 2.00 s  | 1.72 s       | 8.2 s          |
| 150,000 | 150   | 16                     | 3,041,123 | 2,824 ms       | 4.27 s  | 2.35 s       | 365.2 s        |

The first pages of such a list on 150,000 keys miss the 1.5 s budget (the slowest took
4.27 s); a prefix, an agent, a user or a session narrows what each page names. The
figures of these two tables are single requests on a machine that ran other work.

The other statements of a request read the page's own keys: their versions without
text, the text of the one version each entry serves, the bounds and heads, and the
erasure ledger with the refusal check. With ClickHouse alone, the refusal check reads
the refusal scopes of every user of the page in the statement that reads the erasure
ledger, and sends one more statement for the page when any of those users holds a
deletion, two more when a scope holds a deleted text longer than eight tokens. Under the
Postgres memory authority the ledger is read alone; the check then sends one statement
for the sizes of the scopes of every user of the page and, when a scope holds a
deletion, one statement for each 2,000 pairs of user and fingerprint, with at most one
round for anchors and one for passages, all on one pooled connection. The figures come
from `system.query_log`:

```sql
SELECT read_rows, read_bytes, query_duration_ms
FROM system.query_log
WHERE type = 'QueryFinish' AND position(log_comment, '<request id>') > 0
ORDER BY event_time_microseconds
```

## Search and ask

`memory.search`, `search.query` (the `loom_search` tool) and `memory.ask` answer from
what was recorded at another time when the request carries `known_as_of` or `as_of`.
`as_of_basis: "knowledge_time"` on `memory.search` and `memory.ask` reads `as_of` as a
record time, as `known_as_of` is; `stated_dates_only` works as on a read by key.

```bash
curl -sX POST http://localhost:7777/v1/memory.search \
  -H "Authorization: Bearer $LOOM_API_KEY" -H 'Content-Type: application/json' \
  -d '{"org":"dev","namespace":"local","query":"when does the launch ship",
       "known_as_of":"<YYYY-MM-DD>T09:00:00Z"}' \
  | jq '{hits: [.results[] | {memory_key, matched_on, since, recorded_at}], coverage: .coverage.summary}'
```

The search reads the version history of the addressed namespace and nothing else:

1. **The set searched** is each key's newest version at the record time, in the request's
   scope, that today's search would serve in its status: one statement over
   `loom.memory_versions`, with the erasure fence applied in it. A key is left out when a
   delete the caller may read ended it since, when the version held was redacted, when an
   expiry anonymized that version or a later one, when any of its versions is `high`, and
   when a consolidation wrote it. For a caller whose labels read label columns, the newest
   version is one the caller's labels let it read, under each name apart for a caller who
   reads a shadow of the namespace, and a consolidation leaves the key out when it wrote
   it at or before the time asked, or after it in a version the caller may read: a hidden
   newest version that starts after the world time asked, and a hidden consolidation after
   the time asked, change neither the version a hit shows nor whether the key is found,
   and the answer is the one a namespace without them gives. A hidden version that is
   `high`, or that an expiry anonymized at or above the version held, still leaves the key
   out, as does a hidden consolidation at or before the time asked. A key whose version
   that decides the time asked is one the caller may not read is left out, as a read of it
   answers as for a key that never existed; under two names that name counts for nothing,
   and the key is found by the other name's version where a read of it serves that
   version. About a world time, a key whose newest version starts after that time is
   searched when the caller may read a live version of it, and when the version that
   decides is hidden the guards turn the key down, as they do in a namespace without that
   version. A key left out for a hidden version is still searched when the caller's newest
   version of it today under a name is one that name's history lacks or one the retention
   window removes: the guards count it in `pending` or `retention_window`, as a read of
   that key answers and as a namespace without the hidden version counts it. So is a key a
   delete ended since where the retention window removes every delete since, or, for a
   caller whose labels read label columns, when the caller's newest version of it today
   under a name is one the window removes or that name's history lacks. For a caller who
   reads the shadow, a key held under both names is searched by the version a read of the
   key at that time serves: a name whose newest version today the retention window removes
   or whose history lacks it serves none, nor does a name whose version then is of a life
   the window has passed, or states no start under `stated_dates_only`, so the key is
   searched by the other name's version then, if that name held one. About a world time
   each name is judged, as a read of the key judges it, by its version that holds then:
   the newest at the record time that starts by the world time or has no start it could
   hold from, below any that starts later. A name whose version then has ended by the
   world time, or states no start under `stated_dates_only`, serves none, and of two names
   that serve one, a version of a served status (`active`, `conflicted`) is taken first,
   then the newer; the key is still searched by that name's newest version at the record
   time. Under the Postgres memory authority, where the shadow's newest version of the key
   today is another person's kept version, a read of the key judges the shadow by its
   newest version below that one, as with ClickHouse as the authority, but the search
   finds no version of the shadow: a key held in the shadow alone is searched by the
   shadow's version at the record time, and a key the namespace serves a version of is
   searched by the namespace's, so it is no hit where a read of it serves the shadow's.
   The set judges the window at a horizon, the second it is built plus a margin,
   the deadline of one leg but 30 s at least. For a caller whose labels can leave a
   version out, where a window is in force and the guards judge after that second, the
   search serves nothing and answers 503 `BACKEND_UNAVAILABLE` with
   `reason: "search_outlived_horizon"`: send it again. A caller with nothing to leave out
   is not refused: a delete the window removes only after that second still leaves its key
   out, so such a search may count a key fewer in `retention_window` than a read of that
   key then.
2. **Two legs rank the set.** The vector leg orders the stored vectors of the keys
   whose text is unchanged since, by distance to the query: a vector is kept only for a
   key's current text, so a key edited since has none for its old text. The words leg
   scores the first 2,048 characters of each version's text against the query's words.
   The two orders are fused by reciprocal rank. `search_mode` `semantic` or `lexical`
   keeps one leg.
3. **The guards of a read by key** then judge the candidates in rank order: the head
   check, the retention window, the rule of the two clocks and the refusal check. A
   candidate they turn down is not a hit, and the coverage counts it as a read of that
   key does.
4. **The block** caps the rows of one key and keeps the key's newest row, as a search
   with no time field does ([paging](./search-and-ask.md#paging)). The cap reads the
   candidates the rule kept, before any text is read, so about a world time the newest
   row is the one valid then. `candidates_total` counts those candidates, plus the
   fused candidates the guards did not judge. A row of the block that the guards
   turn down once its text is read (the erasure fence hides it, or its version has left
   the history) takes none of the `top_k` places: the next kept candidates are served
   in its place, from one further read of at most `top_k` of them. A hit served that
   only the words leg returned, whose text has its stored vector (the vector leg ranked
   it past its limit, or its
   [codes-first](../../architecture/clickhouse.md#vector-storage) shortlist left it
   out), is then given that vector's distance from one more read of each kind among the
   hits served, a statement per form field's worth of them, and keeps its place.
5. **A key whose history is behind its row** is no candidate, since the legs rank
   versions of the history the caller may read. One statement reads the rows in the
   request's scope that the history holds no version of the caller may read under the
   row's name, at most 1,000 of them, and the coverage lists `pending` with their number.
   A candidate among them that the guards judged is not counted again, since it answers
   as a read of it by its key does, except one they kept that the search did not reach,
   past `top_k` or the per-key cap: that one counts as a key the search never ranked.
   Under the Postgres memory authority the statement reads ClickHouse's copy of the rows,
   so a key whose first write is a parked delivery is not counted.
   A key the set keeps only for the caller's row of it today, though a version the caller
   may not read decides the time asked (step 1), is a candidate like any other: where the
   guards judge it they count it `pending` when the history lacks that row and
   `retention_window` when the window removed it, as a read of that key answers and as a
   search of a namespace without that version counts it.

Each hit carries, beside the fields of a hit of today's search:

| Field                                                   | Meaning                                                                                                                                                                                                                                                                                          |
| ------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `matched_on`                                            | `vector`: the similarity is that of the stored vector of a text unchanged since, whichever leg returned the hit. `words`: none was measured (the text has no stored vector, a shared copy has none at its version, or the search ranked no vector, as in `lexical` mode), and `similarity` is 0. |
| `version`, `recorded_at`, `actor`                       | The version served, when it was recorded and who wrote it.                                                                                                                                                                                                                                       |
| `since`, `superseded_at`                                | `current` when the key still holds that text, else `changed` and when the next version replaced it.                                                                                                                                                                                              |
| `valid_from`, `valid_to`, `valid_basis`, `status_dated` | When the content holds and whether its writer stated it, as on a read by key.                                                                                                                                                                                                                    |
| `withheld`                                              | `refused` on a hit whose text a later deletion withholds. Its `content_excerpt`, `temporal_anchor`, `valid_at` and `source_resource_id` are empty, its `temporal_confidence` is 0, its `verified` is false and its `tags` list nothing, as a read by key of that version serves none of them.    |

Every field of a hit comes from the version row, never from today's row, but these: a
measured `similarity` and `distance` are those of today's stored vector of a text
unchanged since (`todays` names `vectors`), and `matched_on` says whether one was
measured; `rank_score` is the fusion's, and under `explain` its `score_components` say
when the cap seated the key's newest version; `since`, `superseded_at` and `withheld`
say what happened to the key afterwards.

The answer's `coverage` has the shape described above, and four things are particular
to a search:

- `todays` is `["ranking", "vectors", "access"]`: the order is computed with today's
  vectors and embedding model, and the caller's grants are checked as of now. Naming
  them leaves `complete` as it is.
- `kinds` names `shared` at level `exact`, with `retained_from` where the history of
  the namespace's shared copies starts, and every kind the op returns with no time
  field and does not read at another time at level `none`, with the reason
  `this search does not read this kind at a past time`: conversations and tracker
  records on `search.query`, and documents there under `as_of`; at a record time its
  knowledge section answers for documents, and the block merges its entry. A read of
  the kind itself may answer at another level. The coverage sentence says that only
  this namespace was searched.
- On `memory.search`, `legs` holds the `memory` leg, whose `vector` entry names the scan
  the statement read, with `skipped` `version_resolved` for a scope whose graph serves a
  search with no time field ([vector methods of memory
  scopes](../../architecture/memory-architecture.md#vector-methods-of-memory-scopes)).
  The memory section of `search.query` carries no such leg.
- The gap `cut` means candidates ran out before `top_k` hits were found although more
  may match, or the query could not be embedded and the words leg answered alone
  (`degraded` names the provider). It is listed for the kind whose candidates may be
  missing: `memory` for the namespace's own rows, `shared` for the shared copies. The two kinds
  are judged apart, so `cut` is also listed for a kind when one of its candidates the
  search did not judge ranks at or above the last hit, and when a leg returned as many
  candidates of the kind as it may and a candidate it ranked after them could score,
  from that leg alone, what the last hit scores. A candidate that only the vector leg
  returned is scored by its vector rank alone, and one that only the words leg returned
  by its words rank alone, although the leg that left it out may rank it just past its
  limit. The gap does not answer for what a candidate's vector rank and words rank
  together would place among the hits, whether one leg returned it or neither did.

**One namespace.** `namespace_scope: "all_mine"` is refused beside a time field.
`search.query` with a time field and no `namespace_scope` reads the addressed namespace
only; over MCP, `loom_search` with a time field does the same.

**Shared copies.** A search at a record time also returns the copies the namespace
shared then, as a search with no time field adds today's, and `scope: "shared"` returns
those copies alone. A shared hit carries the agent `_shared`, the version that was
current at the time asked, who promoted it as `actor`, and `since`: `current` while that
version is still the shared copy, `changed` when the key was promoted again since
(`superseded_at` says when), `deleted` when the copy was demoted since. A demote records
no request to remove content, so the copy of then is served. With `as_of` and no
`known_as_of` the record time is now, and the copies are today's: a shared copy has no
validity columns.

The text comes from `loom.shared_versions`, which keeps every row written to
`loom.shared` once the table exists; `retained_from` on the `shared` kind is the time of
its first row in the namespace. Two gaps name what that history cannot answer for:

- `before_retained_history` with no count when the time asked is before that first row,
  and no copy is served; with a count, the number of live copies that were shared at the
  time asked and have no row in the history, because they were promoted before it began
  and not since.
- `pending` with a count: the copies whose current row has not reached the history. A
  key that was demoted at the time asked is counted too while its current row is live
  and above the history's newest row of it, and the history holds no row of it after
  that time: the rows missing may hold a promote at or before that time. A copy stays
  counted, and unserved, after an erasure removed a later version of its key: the
  erased version's current row stays above the history's newest row of the key, as a
  demote the history has not received does, and a read does not tell the two apart. The
  answer then reads incomplete although the copy of the time asked could be served.

A copy counted in a gap is not served: its text at the time asked cannot be proved. A
copy promoted before the history began and promoted again after the time asked is
neither served nor counted, since no row held shows that it was shared then.

The guards of a read of the past apply. A copy whose text matches a refusal is a hit
with no text (`withheld: "refused"`), and so is a copy whose record of the rows it was
promoted from names no user Loom can check a refusal for. A copy a redaction scrubbed is
no hit and takes none of the `top_k` places: the next ranked copy is served.
`candidates_total` counts the ranked copies, less each one read that the history no
longer serves. A copy that is not served does not reduce the number of the
namespace's own rows the search judges.
While an erasure that may reach the namespace is unfinished no shared copy is served,
whoever it was promoted from, and the answer states the shared copies as for a namespace
that shares nothing: no gap of theirs and none of them in `candidates_total`. The other
hits keep the `rank_score` of the ranking the copies took part in. A request that requires
a tag, or filters by run, user or session, returns no shared copy: a copy lies under no
user and carries no tag, so `exclude_tags` leaves every copy in. A read by key
(`memory.get`, `memory.get_by_id`, `memory.bulk_get`, `memory.list`) returns no shared
copy with a time field, as without one, and names `shared` at level `none` with the reason
`this op reads no shared copy`. `loom history search --shared` searches the copies alone
and marks each `(shared)` after its key; the dashboard's Recall page labels a shared hit
**Shared copy**.

**One ranking.** The options that shape today's ranking (recipes, rerankers, boosts,
the graph and summary legs, paging) are not read. An option the search cannot honour
exactly is refused with `PAST_TIME_UNSUPPORTED`: `namespace_scope: "all_mine"`,
`page`, `legs` with `sessions`, `bodies` `unit` or `source`,
`entity_filter`, a hard `category`, `quality_filter`, `min_similarity`,
`min_body_chars` and `source_span_chars`, and on `search.query` `namespaces`, a
`sections` list that names no section answering then, the literal filters
(`contains`, `match: "all"`, `uri_prefix`), `expand`, `citation_prior` and, beside
`as_of`, the document filters (`session_ids`, `source_classes`, `formats`,
`block_types`).
`memory.search_trace` refuses a time field: it scores today's
vectors.

**`memory.ask`** writes its answer from the hits of that search alone: no knowledge
document, typed record, precedent or cached answer is read, and none is written. A hit
names whether an attestation binds the text of the version it serves (`verified`), and
while `LOOM_MEMORY_ASK_EXCLUDE_UNVERIFIED_EXTERNAL` is on the model is not given an
`external` hit no attestation covers, as an answer from today's memory holds one out; the
hit stays in `results`. A shared copy at another time names `imported`, so it is never held
there. With no hit, or with the text of every hit withheld, or held out as above, it
abstains without calling a model. `source` is `synthesized`, `retrieval_only` or
`abstained`. Its answer reads `recount` and `personalize` of its own request: with
`recount: false` an answer the server would recount keeps the model's own number, and with
`personalize: false` a recommendation question gets no instruction to answer from the
user's recorded preferences first. For a count question (such as `how many books did I
read` or `the total number of books I read`) the model lists the items it counts before its
number, the server recounts the number from that list, and the answer starts with the
number. The model is given the hits newest first for a question about the latest value and
oldest first for a `how many` count or a question about what came first, and a date the
question resolves to is named to it, a relative one such as `yesterday` against the
request's `observation_date`. A synthesized answer reports its one model call in the fields
an answer from today's memory reports its calls in: `synth_model` is the model that
answered, `synth_calls` is 1, `route_tier` is `strong` with the reason `single_tier`,
`depth` is `excerpt`, and `prompt_blocks`, the `synth_*` token and cost fields,
`pool_facts`, `pool_chunks`, `context_tokens_est`, `grounding` and `count_recomputed`
describe that call; `retrieval_query` holds the text searched when the question carried an
answer format that was split off. `memory_keys` lists the keys a synthesized answer cites
among the hits the model was given, or each of those hits where the answer marks none; a
`retrieval_only` answer lists every hit and an abstention lists none, as an answer from
today's memory does. `memory_key_versions`, `cited_sessions`, `temporal_consistency` and
`citation_concentration` describe that list.

**`search.query`** returns the memory section and, at a record time, its knowledge
section: the addressed namespace's passages as `knowledge.search` with the same
`known_as_of` returns them ([documents](#documents)). Its other sections are listed
skipped with reason `not_at_record_time`, and `coverage`, at the top of the answer,
merges the blocks of the sections that read then. The text of a `loom_search` result
starts with the coverage sentence.

A search at another time counts no recall, credits nothing, parks no page and reads no
cache. It leaves what today's search leaves as the record of a read: the receipt of
each hit served with its text and one exposure-ledger row.

`loom history search QUERY --namespace <ns> --known-as-of <time>` prints one line a hit
and the coverage sentence last; `--answer` asks `memory.ask` and prints the answer above
the hits.

The budget of one search at another time is the 95th percentile of today's search of the
same rows plus 1.5 s.

A search at another time costs about twice a search of today. Each of the two legs
computes the set searched, an aggregation over every version row of the namespace at or
before the time asked: ClickHouse builds the set of an `IN` once for each statement, so
the legs, which run at once, do not share it. For a caller whose labels read label
columns, the set also reads those columns of every version, and about a world time their
start columns, to pick each key's newest version from the versions the caller may read and
to test whether one of them decides, and it reads the scope's heads today, one row a key
and name, to find the keys the head check answers for; for a caller who reads the shadow,
a row key under another person's kept version takes its head from its history. On
clickhouse-local with eight threads, over 500,000 keys with four versions each, one key in
ten under a removal the caller lacks and one in twenty with four versions in the shadow
too, for a caller who reads no shadow it read 2,500,096 rows and 329 MB, held 400 MB and
took 231 ms about the record alone, where a caller with nothing to leave out read
2,000,000 rows and 281 MB, held 267 MB and took 149 ms; about a world time it read 329 MB,
held 398 MB and took 233 ms, against 262 MB, 279 MB and 125 ms. For a caller who reads the
shadow, whose statement reads the version rows twice, it read 4,750,032 rows and 423 MB,
held 1,465 MB and took 1,075 ms about the record alone, and 423 MB, 1,476 MB and 1,111 ms
about a world time. The statement that reads the rows the history holds no version of runs
after the hits are judged and reads the rows and the version rows of the request's scope
once: 1,650,896 rows, 48.7 MB and 40.1 MB of memory in 456 ms on a scope of 150,000 keys
with ten versions each, and 2,750,896 rows, 82.0 MB and 42.8 MB of memory in 625 ms on
250,000 keys, measured with the list's figures above. Its rows and its version rows count
together against the limit on a caller-shaped read.

A burst of searches at another time is admitted like any other requests and takes in
proportion to that cost. The bound is three times: the burst takes at most three times
what the same burst of today's searches takes, and today's searches beside it take at
most three times what they take beside that burst.

`tests/integration/test_past_time_search_scale.py` asserts the budget and both bounds of
a burst of twenty, on 5,000 keys with ten versions each unless `LOOM_PAST_TIME_KEYS`
names another count, and prints the figures of the machine it runs on:

```bash
LOOM_PAST_TIME_KEYS=5000 pytest tests/integration/test_past_time_search_scale.py -m slow -s -p no:randomly
```

## Changes between two times

`memory.changes` lists the keys whose newest version differs between two record times,
with the kind of each change (`added`, `revised`, `retired`, `deleted` or `restored`),
the two versions, the writer's `source_trace` and no memory text. Its `coverage` block
has the shape described above, and `counts` holds the changed keys of each kind over the
whole window on every page. A page never holds a key that a read by key would not serve,
and the counts hold one only when its head changes while the read runs, or, with no
retention window in force, when a `high` key's own expiry passes between two pages
([what changed between two times](./history-and-provenance.md#what-changed-between-two-times-memorychanges)).
`memory.history` takes `since`, `until` and `cursor` to page one key's revisions in a
period.

## Skills and guides

What an agent did at a past time depended on the skill it was served and on its
namespace's guide as much as on its memories. `skill.get` and `namespace.guide_get`
take `known_as_of` and answer which revision was in force then. Both kinds have one
clock, the record time, so neither takes `as_of`.

| Operation             | Answers at `known_as_of`                                 | Recorded to     |
| --------------------- | -------------------------------------------------------- | --------------- |
| `skill.get`           | The revision of a namespace's skill published then       | the second      |
| `namespace.guide_get` | The guide revision that was current then, cleared or not | the millisecond |

Both answers carry `since` (`current` when that revision is still the one in force,
`changed` when it is not), `superseded_at` (when it stopped being in force, null while
`current`) and `coverage`. The block names the kind read (`skills` or `guides`) at
`exact` with `retained_from`: the first stored act of the skill (for a caller who may
not write to the namespace, the oldest `publish` of a revision they may read), or its
newest delete when that is later, or the first stored revision of the guide. Every other
kind is at `none`. A read by `revision` is today's read and carries none of these
fields.

- **A skill.** The acts recorded by the time asked are folded by the rule that decides
  what is served today, so the answer is the revision a session was served then.
  `recorded_at` is when it was published. Its text is under `content` and `files` only
  while it is still the published revision; otherwise it is under `unserved_content`
  and `unserved_files`, as text to read and never to follow
  ([read a skill](../skills.md#read-a-skill-as-it-was-served-at-a-time)). `state` and
  `revision_state` are today's, and the block's `todays` says so. Nothing published
  then answers `found: false`. A time before the skill's newest delete lists
  `before_retained_history`, since the rows a delete removes cannot be told from rows
  that never were. Until they are removed, a revision deleted since answers
  `found: false` with `since: "deleted"`. Its text is returned at no time.
  `open_draft` is null, and `history` holds the acts recorded by the time asked.
- **A guide.** The answer is the newest revision written by the time asked, with
  `updated_at` as its record time. A revision that cleared the guide answers
  `found: false` with its number.
- **Access is today's.** A caller who may not write to the namespace reads a revision
  at a time only where a read by its number would answer it today: a skill that serves
  nothing now, a draft and a rejected revision answer as a skill that does not exist,
  with the block of a skill that holds no history.
- **Gaps.** A time before the first stored act or revision lists
  `before_retained_history`: rows a delete or an erasure removed cannot be told from
  rows that never were. An act stamped in the second asked, or a guide revision in the
  millisecond asked, is counted and listed as `below_precision` with `count: 1`, since
  it may have been written just after the time asked. For a caller who may not write to
  the namespace, the acts listed are those that decide what is served, such as a
  `publish` or an `archive`, and the delete the block is dated from; a save, a reject
  and any other delete are listed to the namespace's writers alone. A time inside the
  settle window lists `pending`.
- **Erasure.** While an erasure of the namespace is unfinished, and after it, both
  reads answer as a namespace that holds neither.
- **Refusals.** `known_as_of` with a non-zero `revision` answers `AS_OF_AMBIGUOUS`; a
  time after now `KNOWN_AS_OF_IN_FUTURE`; `kind: "builtin"` with `known_as_of`
  `PAST_TIME_UNSUPPORTED`, since a built-in skill is the serving build's file and has
  no recorded history. `skill.list` and `namespace.guide_history` take no time field.

A read at a time notes a read receipt only when it answers the text the skill serves
now. `loom history get --skill <name> --namespace <ns> --known-as-of <time>` and
`loom history get --guide --namespace <ns> --known-as-of <time>` print the revision,
whether it changed since, its text (a skill's under "not served now" when it is) and the
coverage sentence last. In the dashboard, a skill's page and the guide dialog show
"As recorded at": with a time set they show the revision of then, read-only, with
"changed since" or "removed since".

## Documents

`knowledge.get` and `knowledge.search` take `known_as_of` and answer from the chunks
of the ingestion that was live then. Documents have one clock, the record time, so
neither takes `as_of`. `knowledge.get` also takes `revision`, which answers one
ingestion by its number and is not combined with a time
([reading a document at a past time](../knowledge.md#reading-a-document-at-a-past-time)).
`knowledge.inspect` with `source_uri` lists the document's ingestions under
`revisions`, newest first, at most 50. A read at a past time never returns a
document's original file. It reads today's row of the document as a read of today
does, the one the caller is served under the namespace or its derived shadow, so a
document stored with a label is read by a reader of its label set, and an address whose
rows the caller may not read answers `found: false`, as one that holds nothing. It reads
the passages of the namespace and of its derived shadow that the caller's label
condition admits, and judges each ingestion by the retirements filed under the name it
is stored under, so a labelled document deleted or replaced by then is not served;
`knowledge.inspect` dates each revision's retirement the same way. A read at a time,
and one by revision, finds the document's newest ingestion live then, or the newest that
records the revision asked, before it applies the caller's label condition: when the
caller may not read that ingestion, the read answers `found: false` and the search leaves
the document out, never serving an older ingestion in its place. A person's kept
revision of a shared document, stored in the shadow at its address, is no ingestion of
the document for another reader: the reads leave it out first, so another reader is
answered as if it were absent, by time and by revision alike. Three kinds of kept
revision are not left out, and are judged as any newer ingestion the caller may not read:
on a shadow loaded whole, one whose set was stored since the replica loaded its sets,
until the label set watermark moves (`acl_watermark_poll_seconds`) or the copy's TTL
(`grant_cache_ttl_seconds`) passes; under the Postgres memory authority, one whose set
lies past the sets a shadow's read keeps; and, on a shadow loaded whole or under the
Postgres memory authority, one whose set was removed
([reading labelled rows](../../architecture/labels.md#reading-labelled-rows)). The
records `knowledge.restore` writes are read for the same names (deleted and restored,
below).
An answer carries the `label` of today's row, and `labelled` as its audience label when
that row or a passage it serves is stored in the shadow; each passage is masked for the
document stored where its chunk is. A search hit is read where its chunk is stored too:
its audience label, masking, title and link are its stored document's.

| Operation          | Answers at `known_as_of`                                  | Block              |
| ------------------ | --------------------------------------------------------- | ------------------ |
| `knowledge.get`    | The document's passages of the ingestion live then        | `history_coverage` |
| `knowledge.search` | The best passages among those live then, in one namespace | `coverage`         |

- **Levels.** A document not written since the time asked is answered whole
  (`as_recorded: "exact"`). One written since is `identified`: the passages recorded
  then, with today's title, description, tags and metadata, since the full text and the
  row of an earlier ingestion are not stored. A mirrored copy keeps no history: it
  answers `found: false` with the kind at `none`.
- **Ranges and pages.** On an exact answer `lines` and `chars` serve that span of the
  text, and a reply budget pages it as it pages a read of today, each `cut.next`
  carrying the same `known_as_of` or `revision`. An identified answer holds passages, not
  one text: `lines` or `chars` is refused with `PAST_TIME_UNSUPPORTED`, and a reply budget
  serves the passages a whole passage at a time, `cut.next` naming the passages served.
  Each `cut.next` also names what it counts (`reply_unit`: `chars` or `passages`). A
  document written again between two pages can turn an exact answer identified: a
  continuation of the whole text is then answered from the first passage with
  `set_changed: true`, and a `lines` or `chars` continuation is refused, so the read
  starts again without them. A continuation that names other passages than those
  recorded now is answered from the first passage the same way.
- **What is today's.** `todays` names `access` on every answer; `title`, `description`
  and `tags` on a `knowledge.get` of passages of an earlier ingestion of a document live
  now; `title`, `tags`, `ranking` and `vectors` on a search, which ranks with the model,
  the statistics and the reranker in use now.
- **Gaps.** `todays` counts the answers whose text is an earlier ingestion's.
  `before_retained_history`: the time is before the oldest stored ingestion the caller
  may read, in the namespace or its derived shadow. `retention_window`: the time is
  older than the chunk retention window, the audit log's, or, in a namespace that holds
  a document of class `imported` the caller may read, there or in its derived shadow,
  the time a replaced version of such a document is kept
  (`LOOM_KNOWLEDGE_RETIRED_VERSION_PURGE_SECONDS`, seven days by default), so a chunk or
  a restore's record of then may be gone.
  `below_precision`: a retirement is stamped in the second asked, the precision a
  retirement is recorded to. It counts only when the caller is served the ingestion it
  retired, judged by that ingestion's own chunks under the label condition the document
  reads take: the retirement of a document stored with a label counts for a caller whose
  label scope admits the label, and of one that carries a removal the caller does not
  hold for none. One whose chunks are gone or stamped by an erasure counts for none
  either. A delete a restore undid since counts by the restore's record, and only when
  `audit.list` would serve the caller that record: the record of a document stored with
  a label counts for a caller whose label scope admits the label
  ([audit rows of labelled rows](../../architecture/labels.md#audit-rows-of-labelled-rows)),
  and one whose labels cannot be read counts for none. Such a record still keeps the
  document it says was deleted at the time asked out of every answer.
  `knowledge.get` lists it only when a retirement decides the answer: a
  document whose row, live or deleted, was stamped at or before the time asked is
  answered from that stamp, which is exact. `not_recorded`: a document in the answer
  was restored after the time asked with no recorded delete time (`restored_since` on
  the document or the hit), so it may have been deleted then. `cut`: more restore
  records follow the time asked than one read takes, or a search left out a document
  whose passages of then are stored under another embedding model (below). `pending`:
  the time asked is inside the settle window, or, on a read by `revision`, the record
  time of the ingestion that answers is.
- **Another embedding model.** A search reads the passages stored under today's
  embedding model. When an ingestion live at the time asked is stored under another
  model alone and a hit of it would be served, the block lists `cut`, and its sentence
  says that documents live then hold passages under another embedding model. An
  ingestion stored under today's model too, as a moved document's can be, is one the
  search reads and lists nothing. The ingestion is judged as a hit is: it is inside the
  request's filters, and its document is live now, was not deleted at the time asked, is
  no withheld copy and is under no unfinished erasure. After `LOOM_EMBEDDING_MODEL`
  changed, a search at a time before a document was written again under the new model
  does not find that document, and `loom rechunk --apply` does not change that, since it
  writes a new ingestion. The gap names no document and carries no count:
  `knowledge.list` gives the addresses of the namespace's documents, and `knowledge.get`
  with the same `known_as_of` reads each as it was, since it reads an ingestion's
  passages under whichever model stores them. One search judges at most 256 ingestions
  with passages under another model, those stored under today's model too included; when
  it left none of them out and more follow, the block lists `cut` in the words of a read
  cut at its bound.
- **Deleted and restored.** A document deleted at the time asked answers `found: false`,
  and so does one whose delete was undone later: the record a `knowledge.restore` writes
  holds the delete time and the version it restored. `knowledge.restore` files the
  record under the namespace with the document's label, which names the derived shadow
  for a document restored there. A record speaks for the name its label names, the
  namespace when it names none, and is read when the read takes passages from that name:
  it leaves out only the passages stored under that name, so a document at the same
  address under the other name that was live then is still served. A restore that
  recorded no delete time marks only an answer that serves passages stored under its
  name (`restored_since`, `not_recorded`). A document deleted since is read by its
  address (`since: "deleted"`) and is not found by a search.
- **Erasure.** A chunk an erasure stamped is never returned, and while an erasure that
  may cover a document is unfinished the document answers as one that does not exist.
- **Withheld copies.** A copy of an assigned source nobody verified within the bound is
  never returned, whatever it served at the time asked: `knowledge.get` with
  `known_as_of` or `revision` answers `found: false`, as at an address that holds
  nothing, and a search at a time leaves the copy out
  ([copies of a connection nobody verified](../../architecture/document-sources.md#copies-of-a-connection-nobody-verified)).
- **Refusals.** `known_as_of` with `revision` answers `AS_OF_AMBIGUOUS`; either with
  `include_superseded` `VALIDATION_FAILED`; a time after now `KNOWN_AS_OF_IN_FUTURE`;
  `as_of` `PAST_TIME_UNSUPPORTED`. A search at a time reads one namespace in relevance
  order: `namespaces`, `namespace_scope: "all_mine"`, `order: "recent"`, a `cursor`,
  `live_sources`, `glossary`, `sources`, `kinds`, `date: "created"`, `expand` and
  `citation_prior` answer `PAST_TIME_UNSUPPORTED`.

A read at a time leaves the receipt today's read leaves and writes nothing else.
`loom history document` and `loom history search --documents` print these answers with
the coverage sentence last.

## Typed records and definitions

`memory.record.query` takes both time fields and reads the records' version history, not
the current records. With `known_as_of` it returns the records the query with no time
field returned at that record time, so a record whose `valid_to` had passed by then is not
among them, unless it is a requirement, hypothesis, experiment or decision record, which
that query serves whatever its end. With `as_of` it returns, for each logical key, the
record that applied at that world time: among the records that had started by then
(`valid_at`, or the time the record was first written when it states none), the one first
written last decides the key. It is served while it holds: its status is `active` or
`superseded`, and its `valid_to` is empty or after the time asked. A time equal to
`valid_to` is outside the record. A `rejected` or tombstoned record that decides a key
serves nothing, and no older record of the key comes back. So does a record an unfinished
erasure leaves out (below) that decides a key: the key serves nothing while the erasure
runs. A requirement, hypothesis or experiment record is its writer's own, and the query
with no time field returns each writer's record of a key, so with `as_of` the record that
applied is chosen in each writer's records of the key, one for each writer: a record the
caller may not read, or one that serves nothing, leaves out that writer's record alone. A
record written with no key is its own logical key. Filters and predicates select as they
do with no time field.
For a caller whose label condition leaves out a removal or reads some of the label sets
of the namespace's derived rows, a record the caller may not read now, by the label of its
current row or, while it is its key's active record, of its writer's memory row at the
key, is returned at no time. The read judges it before its `limit`, and where the record
history starts counts none of its versions: a page holds `limit` records the caller reads
while more follow, and `truncated` and the coverage answer as in a namespace that never
held the record. Any other caller's condition names the namespace alone, and keeps none of
its records from them.

Each row is the version row chosen and carries `version`, `recorded_at`, `since`
(`current`, `changed` or `deleted`) and `superseded_at`, and under `as_of` its
`valid_basis` (`stated` or `first_write`). The coverage block names the memory kind at
`exact`, lists `before_retained_history` for a record time before the namespace's first
record version the caller may read and `pending` inside the settle window, and under
`as_of` counts the rows that state no date under `date_not_stated`. An answer that holds a
record is never before the retained history, so by default the read asks where the record
history starts only for an empty answer. With `LOOM_PAST_TIME_RETAINED_FROM=true` every
read asks and reports it as `retained_from` ([coverage](#coverage)). A record an erasure
removed is not returned at any time: the erasure deletes its version history, a read that
runs during the erasure leaves out the records it may reach (a user erasure's user's, and
under an erasure of a person's words whose decisions reach the namespace the decision
extractor's), and a record whose current row is gone or was tombstoned in place is
dropped. The read leaves the erasure's records out before it takes `limit` rows, so they
take no place in the answer and `truncated` counts none of them: while such an erasure
runs, a decision query with `known_as_of` still returns the decisions other writers
recorded, and one with `as_of` those that decide a key no left-out record decides. The
ledger is read after the records; when it names an erasure the read did not leave out, the
read runs again without that erasure's records, and a ledger that changes at each of three
readings answers 503 `BACKEND_UNAVAILABLE`. `memory.record.history` drops the versions of
those records too. A redaction of a decision deletes its record, and no other record
stands in for it.

`memory.definitions.list` takes `known_as_of`. It lists the definitions the namespace
shared at that record time, from the history of shared copies, and grades each against
its source as the memory history held it then, with the rules that grade today's list.
A source labelled `high` in any version is `high` at every record time, as for every
read of the past, so a definition whose source was labelled `high` after the time asked
reads `lapsed` at that time too, with `sensitive` when no other reason lapses it first.
The coverage block names shared copies and memory at `exact`; a time before the first
shared version of a definition lists nothing and names `before_retained_history`. A copy
an erasure
removed or a redaction scrubbed is not listed or counted, nothing is listed while an
erasure that may reach the namespace is unfinished, and a copy whose text its writer
deleted since is listed by its key with no term and no verdict.

`loom history list --records <schema> --namespace <ns>` with `--known-as-of` or
`--as-of` prints one line a record, and `--filter FIELD=VALUE` keeps the records whose
field holds that text. `loom history list --definitions --namespace <ns> --known-as-of
<time>` prints one line a definition and their count against the ceiling. Both print the
coverage sentence last, and exit 3 with `--fail-incomplete` when the answer is not
complete.

## Reads that filter today's state by a date

Four graph reads and one tracker read take `as_of` and keep no history. Each answers
from today's state and says so in the block it returns when the field is sent.

- `facts.list`, `facts.related`, `facts.traverse` and `facts.path` filter today's graph
  to the edges valid at `as_of`. The block names the graph at `today_only`, lists the gap
  `todays`, and is never complete. `facts.list`, `facts.related` and a `facts.traverse`
  with `labeled` or `relations` count no link of a redacted version, nor of a version at
  or below its key's newest version an expiry anonymized, as `memory.history` lists both
  without their text. That version is read in the namespace itself: one an expiry
  anonymized in its derived shadow leaves the links counted. Where those reads test the
  rows behind a relation
  ([what a graph read serves](../entity-graph.md#what-a-graph-read-serves)), they serve
  at no `as_of` a relation that only such versions stated. A later version that holds
  the same text again shares the earlier version's link, which counts at no `as_of`
  either. A `facts.path` with `labeled` or `relations` tests no row
  ([limits](../entity-graph.md#limits)).
- `tracker.duplicate_check` takes only items created before `as_of` as candidates, each
  with its open or closed state then. The block names the tracker at `identified` and
  lists `ranking`, `vectors`, `access` and `title` as today's. An empty `as_of` is now
  and returns no block.

None of the five has `known_as_of`: sending it is refused with `PAST_TIME_UNSUPPORTED`.

Every operation whose request has a time field returns the coverage block when the field
is sent, with three exceptions. `namespace.rollback` is a write whose `as_of` is the time
it restores to, `memory.search_trace` refuses every time field, and the `as_of` of
`code.changed_paths` is a commit, not a time. Every other operation refuses the three
field names.

## What can be answered

`namespace.history_coverage` (viewer) says what a read of a namespace at another time
can answer for, before any content is read. Its answer holds no key, no value and no
identifier of a row.

- An instant: `known_as_of`, `as_of`, both, or neither. Neither asks about now. The
  answer's `coverage` states what holds for the whole namespace, as the block of a
  `memory.get` or a `memory.list` at the same scope and time states it: the same clock,
  instants, precision and retention window, and the gaps `before_retained_history`,
  `retention_window` and `pending`. A gap that one key or one page decides (`cut`,
  `date_not_stated`, `below_precision`, a key that is `not_retained` or whose history is
  behind) is listed by the read of content alone, so that read may be incomplete where
  this answer is complete. `kinds` names every kind of content, `retained_from` of
  memory is always read, and `valid_basis` is null, since no answer is counted.
- A period: `since`, with `until` defaulting to now, both record times. `coverage` is
  the block at `until`, `coverage_start` the block at `since`, and `changes` holds the
  counts of `memory.changes` for the same bounds: `added`, `revised`, `retired`,
  `deleted` and `restored`. `memory.changes` lists `before_retained_history` in its one
  block when `since` is before the history; here that gap is in `coverage_start`.

A request names an instant or a period. `until` without `since`, `since` beside
`known_as_of` or `as_of`, and an `until` at or before `since` are refused with
`VALIDATION_FAILED`; a record time after now with `KNOWN_AS_OF_IN_FUTURE`.

Each kind is answered at one level:

| Kind            | Level        | Why the level is not exact                              |
| --------------- | ------------ | ------------------------------------------------------- |
| `memory`        | `exact`      |                                                         |
| `shared`        | `exact`      |                                                         |
| `documents`     | `identified` | the passages recorded then, with today's title and tags |
| `skills`        | `exact`      |                                                         |
| `guides`        | `exact`      |                                                         |
| `receipts`      | `none`       | this kind is not read at a past time                    |
| `graph`         | `today_only` | the graph is read as projected today                    |
| `conversations` | `none`       | this kind is not read at a past time                    |
| `code`          | `none`       | this kind is not read at a past time                    |
| `tracker`       | `none`       | this kind is not read at a past time                    |

`exact` is the content held then; `identified` is the items held then with some of
today's content; `today_only` is today's state; `none` means no read of the past reads
the kind. A kind at `none` is not a gap and does not make the block
incomplete.

`retained_from` of `skills` is when the namespace's oldest stored act on a skill was
recorded, of `guides` when its oldest stored guide revision was written, and of
`documents` when the oldest stored ingestion the caller may read, in the namespace or
its derived shadow, was recorded: one aggregate each, with no text. A caller who may not
write to the namespace is dated from the oldest `publish` act, since the time of a draft
is its writers' to read. A caller who may not read the namespace is given neither.

The bounds and the counts are read under the caller's read scope and labels: a token
bounded to one user learns where that user's rows start, not where the namespace's do,
and no caller learns where a version it may not read starts the history. While an
erasure that may reach the namespace is unfinished, the answer is the one the
namespace gives without the rows the erasure may reach, and nothing in it says an
erasure is pending. The op writes nothing: no receipt, no exposure-ledger row and no
usage event.

An instant reads the oldest version of the namespace, one aggregate over its version
range: on 250,000 keys with ten versions each it answers in 108 ms at the median and
187 ms at the 95th percentile, inside its 500 ms budget. A caller who reads a label set
of the derived shadow has the aggregate read `label_set_id` over the shadow's range, and
one who lacks a removal the namespace's rows carry has it read `reach_removed` over the
whole range. At that size, with one key in ten in the shadow, it reads 21 MiB for a
caller with neither, 26 MiB with a shadow set alone, 41 MiB with a missing removal alone
and 47 MiB with both, where it takes 40 ms against 22 ms for a caller with neither,
inside the same budget. A period adds the counts pass of the change list and is held to
that list's budget of 1.5 s.

```bash
LOOM_PAST_TIME_KEYS=250000 python -m pytest tests/integration/test_history_coverage.py -m slow -s
```

`loom history coverage --namespace <ns>` prints one line a kind, what the answer would
leave out, for a period the counts, and the coverage sentence last; `--fail-incomplete`
exits 3 when the block, or either block of a period, has a gap. In the dashboard, the
time control of the Memories page and of a memory's **History** section asks this
operation when a time is chosen, before the page reads content, and shows its sentence
until the content answer's own block arrives. Its popover lists the kinds and the
gaps, and for a time before the retained history it offers **Earliest recorded**, which
sets "As recorded at" to the start of the history.

## Refusals

| Code                    | When                                                                                                                                                                                                                                                                                                                                         |
| ----------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `PAST_TIME_UNSUPPORTED` | A time field on an op that has none, over HTTP or MCP. `unsupported_args` names it.                                                                                                                                                                                                                                                          |
| `PAST_TIME_UNSUPPORTED` | A time field with `follow`, `if_version`, `include_recall_breakdown`, `include_shared` or `include_embedding_models` on `memory.get`, or with a `chunk:` key.                                                                                                                                                                                |
| `PAST_TIME_UNSUPPORTED` | A time field on `memory.list` with `offset`, `sort_by: score`, `quotas`, `count_only`, `known_version`, `include_tombstoned`, `contains`, `instruction_state` or `marker`.                                                                                                                                                                   |
| `PAST_TIME_UNSUPPORTED` | A time field on a search or an ask with an option [only today's state answers](#search-and-ask), and any time field on `memory.search_trace`.                                                                                                                                                                                                |
| `PAST_TIME_UNSUPPORTED` | `known_as_of` on `skill.get` with `kind: "builtin"`.                                                                                                                                                                                                                                                                                         |
| `AS_OF_AMBIGUOUS`       | `known_as_of` with a non-zero `revision` on `skill.get` or `namespace.guide_get`.                                                                                                                                                                                                                                                            |
| `PAST_TIME_UNSUPPORTED` | `known_as_of` on `knowledge.search` with `namespaces`, `namespace_scope: "all_mine"`, `order: "recent"`, a `cursor`, `live_sources`, `glossary`, `sources`, `kinds`, `date: "created"`, `expand` or `citation_prior`.                                                                                                                        |
| `PAST_TIME_UNSUPPORTED` | `lines` or `chars` on a `knowledge.get` at a past time that answers the passages of an earlier ingestion (`as_recorded: "identified"`).                                                                                                                                                                                                      |
| `AS_OF_AMBIGUOUS`       | `known_as_of` with `revision` on `knowledge.get`.                                                                                                                                                                                                                                                                                            |
| `AS_OF_AMBIGUOUS`       | `version` with `known_as_of` or `as_of`; `known_as_of` with `as_of_basis: "knowledge_time"`.                                                                                                                                                                                                                                                 |
| `KNOWN_AS_OF_IN_FUTURE` | A record time after now, `since` and `until` of `memory.changes` and of `namespace.history_coverage` included.                                                                                                                                                                                                                               |
| `VALIDATION_FAILED`     | `stated_dates_only` with no time field; a `cursor` with no time field, or with a scope, time field or filter other than the ones it was issued for; an `until` at or before `since` on `memory.changes` or `namespace.history_coverage`; on `namespace.history_coverage`, `until` without `since`, or `since` with `known_as_of` or `as_of`. |

Every code above is a 422. Three more refusals are not about the request's fields:

| Code                  | Status | When                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| --------------------- | ------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `VALIDATION_FAILED`   | 422    | A read needs more rows, time or memory than the deployment allows one request ([limits](#limits)). The message says how to narrow it.                                                                                                                                                                                                                                                                                                                 |
| `PROJECTION_BEHIND`   | 503    | Under the Postgres memory authority, ClickHouse does not yet hold every revision the namespace committed that the caller's label scope admits, and the wait at the barrier ran out. Retryable. A `memory.record.query` that waits there waits for every revision, one the scope does not admit included, and also answers it while a memory delivery of the namespace is parked, and a retry answers the same until an operator restores publication. |
| `BACKEND_UNAVAILABLE` | 503    | The erasure ledger changed during each reading one request makes of it, as while erasures keep arriving in the org. Nothing is served on an erasure check that did not settle. Retryable. A search at a past time by a caller whose labels can leave a version out answers it with `search_outlived_horizon` when a retention window is in force and its guards judge its candidates after its set's horizon ([search and ask](#search-and-ask)).     |

`memory.bulk_get` with a time field reads each key under the identity the request names,
without the fallback to the user's other sessions that today's read applies.

## What a past-time read leaves behind

A past-time read writes no memory. It refreshes no expiry, counts no recall, credits no
usage, parks no page and reads or writes no cached answer. It leaves what a read with no
time field leaves as the record of a read: an exposure-ledger row of the keys served by
`memory.get`, `memory.bulk_get`, `memory.list` and a search; a read receipt for each
item a read by key or a search served with its text, marked with the record time the
answer was read at; and a `memory.sensitive_read` audit row for each served value of a
`high` key.
`memory.changes` serves no memory text and leaves the exposure-ledger row of the keys a
page lists; `namespace.history_coverage` leaves nothing.

## Consistency

- **The settle window.** A write may still land with a stamp at or below a record time
  for the read timeout plus the write timeout plus 60 seconds after it. A record time
  nearer than that is not `settled`: the answer lists `pending`, and a key with no
  version yet answers `pending` instead of `no_recorded_assertion`.
- **The Postgres memory authority.** A past-time read first waits at the delivery
  barrier until ClickHouse holds every revision the namespace committed that the
  caller's label scope admits, or answers 503 `PROJECTION_BEHIND`. Content then comes
  from ClickHouse's version history, and the head check and the refusal check read the
  authority's own heads ([storage authority](../../architecture/storage-authority.md)).
  A past-time `memory.record.query` waits only for a caller whose label condition leaves
  out a removal, once, before its first statement: that statement and the one that reads
  where its record history starts judge each record by ClickHouse's copy of its writer's
  memory row. It waits for every memory row the namespace committed, and answers 503
  `PROJECTION_BEHIND` while a memory delivery of the namespace is parked.
- **An older build.** A server that does not read the time fields serves today's state
  with no past-time `coverage` and names the field in `ignored_args`. Every SDK turns
  that answer into an error ([a client checks the coverage](#a-client-checks-the-coverage)).

## Limits

A past-time read is a caller-shaped read: each statement runs under the deployment's
ceilings for one request, and a read that passes one is refused with a 422, never
answered in part ([configuration](../../reference/configuration.md)).

| Limit                                                | Setting or bound                                                                                   | Default       |
| ---------------------------------------------------- | -------------------------------------------------------------------------------------------------- | ------------- |
| Rows one statement may read                          | `LOOM_CH_CALLER_SHAPED_MAX_ROWS_TO_READ`                                                           | 500,000,000   |
| Seconds one statement may run                        | `LOOM_CH_CALLER_SHAPED_MAX_EXECUTION_S`                                                            | 30            |
| Bytes of memory one statement may use                | `LOOM_CH_CALLER_SHAPED_MAX_MEMORY_BYTES`                                                           | 4,000,000,000 |
| Versions of one key the rule walks                   | under each name, the newest 256 the caller may read at or below the record time, among at most 512 | fixed         |
| Versions of one key a run's revisions are matched on | under each writer and name, the newest 512 the caller may read, among at most 1,026                | fixed         |
| Keys one list page judges without listing them       | 1,000                                                                                              | fixed         |
| Rows with no version in the history one read counts  | 1,000                                                                                              | fixed         |

A setting of 0 leaves that ceiling to the ClickHouse profile of the user the reads run
as.

## Command line and MCP

`loom history` reads the past from a terminal. An action that reads at a time prints
the coverage sentence last.

| Action     | Operation                                                            |
| ---------- | -------------------------------------------------------------------- |
| `get`      | `memory.get`, `memory.get_by_id`, `skill.get`, `namespace.guide_get` |
| `list`     | `memory.list`, `memory.record.query`, `memory.definitions.list`      |
| `search`   | `memory.search`, `memory.ask`, `knowledge.search`                    |
| `changes`  | `memory.changes`                                                     |
| `versions` | `memory.history`                                                     |
| `document` | `knowledge.get`, `knowledge.inspect`                                 |
| `run`      | `run.reliance`, `run.list`                                           |
| `coverage` | `namespace.history_coverage`                                         |
| `amend`    | `memory.amend`                                                       |

`get`, `list` and `search` take `--known-as-of`, `--as-of`, `--stated-only`, `--json`
and `--fail-incomplete`, which exits 3 when the answer's coverage is not complete or it
carries none ([CLI reference](../../reference/cli.md)).

Over MCP, `loom_search` and `loom_memory_get` take `known_as_of` and `as_of` where the
tool listing shows them, and every op on this page takes its time fields through
`loom_op`. The text of a tool result starts with the coverage sentence. The dashboard's
controls are in [reading a past time](../dashboard.md#reading-a-past-time).

## Python

With a time field, `get` and `get_by_id` return the whole answer and never `None`, so
the verdict and the coverage are always there to read.

```python
answer = await agent.memory.get("customer/4812/plan", known_as_of=moment)
if answer["verdict"] == "value":
    print(answer["value"], answer["since"])
if not answer["coverage"]["complete"]:
    print(answer["coverage"]["summary"])
```

`list` takes the same time fields and `cursor`:

```python
page = await agent.memory.list(prefix="customer/", known_as_of=moment)
while True:
    for entry in page["entries"]:
        print(entry["memory_key"], entry["verdict"], entry["since"])
    if not page.get("next_cursor"):
        break
    page = await agent.memory.list(
        prefix="customer/", known_as_of=moment, cursor=page["next_cursor"]
    )
```

`loom history list --namespace <ns> --known-as-of <time>` prints a page with its
coverage, `--all` follows the cursor to the end, and `--fail-incomplete` exits 3 when
the answer has a gap. Of the keys drawn from documents read through their own access
lists, a list lists those you wrote. `--include-per-item` sends `include_per_item: true`,
which asks for every such key you may read, within each collection's `bulk_per_item`
limit ([which reads serve per-item
content](../../architecture/access-lists.md#which-reads-serve-per-item-content)). When
an answer counts keys it left out for want of it, a line before the coverage sentence
gives the count and names the flag: each page counts those of its own window, and
`--all` adds the pages' counts up. When an answer names a collection limit that
withheld such keys, a line names that limit.

`search` and `ask` take `known_as_of`, `as_of` and `stated_dates_only`. The search
result carries `coverage`, and each hit `matched_on`, `recorded_at` and `since`:

```python
hits = await agent.memory.search("when does the launch ship", known_as_of=moment)
for hit in hits:
    print(hit.memory_key, hit.matched_on, hit.since, hit.content_excerpt)
print(hits.coverage["summary"])

answer = await agent.memory.ask("when does the launch ship", known_as_of=moment)
print(answer["answer"], answer["coverage"]["complete"])
```

## What a run was served

`run.reliance` with `include_content` returns, for each revision a run was served, the
text the history holds of it beside what the item says today
([what it was served, as it was then](../runs.md#what-it-was-served-as-it-was-then)).
Its `coverage` has the record clock, `known_as_of` the instant of the call with
`record_defaulted: true`, and these kinds:

| Kind        | Level                                                                 | Gaps                                                                                                                                    |
| ----------- | --------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------- |
| `receipts`  | `identified`                                                          | `before_retained_history` (no receipt at or before the run's start), `not_recorded` (no served item, or reported and never read), `cut` |
| `memory`    | `exact`, or `identified` when a revision matched by `nearest_version` | `retention_window`, `not_recorded` (revisions with `match: "none"`), `cut`                                                              |
| `documents` | `identified`                                                          | `not_recorded`, `cut`; the title, tags and access are today's                                                                           |
| `skills`    | `exact`                                                               | `not_recorded`                                                                                                                          |

The three content kinds are listed only with `include_content`. `complete` is true only
when no gap is listed. The removal rules above apply to each text: an erased key
answers as one the history never held, a redacted version is its marker, and a `high`
key's text is read by key alone. `run.list` with `served_key` carries the `receipts`
kind.

A memory revision is matched on the versions of its key under each writer and name: the
newest 512 the caller may read, and the versions it may not read above the 512th of them,
every one of a list with fewer, at most 1,026 versions a list. `cut` is listed under
memory for a key whose list under a name whose newest version the caller may read holds
more than 512 readable versions or reaches 1,026 versions, and a revision named below the
lowest version of that list answers `match: "none"` unless a readable version holds its
content hash. A version the caller may not read takes none of the 512 places, holds no
content hash a receipt can match, and makes no writer hold the key whose version of today
`now` shows. The run may have been served such a version, so a revision answers
`match: "none"` when it names that version exactly, when that version lies at or below it
under another writer, and when it is the newest version at or below it of the one writer
that holds the key; the item's `now` still shows the version of today of the one writer
whose versions the caller may read.

## A client checks the coverage

Every SDK raises when a request with a time field gets an answer whose `coverage` has
no `clock`, the field a read of another time always sets:
`PastTimeNotAnswered` in Python and TypeScript, `Loom::PastTimeNotAnswered` in Ruby,
`Error::PastTimeNotAnswered` in Rust, and an error with code `PAST_TIME_NOT_ANSWERED` in
Go, Java and .NET. A block without `clock` covers today: `search.query` answers one on
every request, and `memory.get`, `memory.get_by_id`, `memory.list`, `memory.history`,
`memory.record.query` and `memory.record.history` on every read of the present. A server
that does not read the time fields, such as an older build during a rolling upgrade,
serves today's row and names the field in `ignored_args`; the check keeps that row from
being read as the answer for the time asked. The error is retryable. `namespace.rollback`
and `memory.search_trace`, whose answers have no `coverage` block, are not checked, and
neither is `tracker.duplicate_check`, whose `as_of` is a string that is empty for now. The
Java and .NET clients take the two time fields on their typed `get` and reach every other
op through their generic call. The Python client applies the same check to `run.reliance`
sent with `include_content`, `keys` or `request_id`, and to `run.list` sent with
`served_key`.

Search over another time is described in
[validity time](./writing.md#validity-time-valid_at-and-valid_to); the version list of
one key is in [history and provenance](./history-and-provenance.md#versions-memoryhistory).

In the dashboard, the Memories page lists the namespace at another time and the
**History** section of a memory reads the key at another time: see the Memories row of
[the pages](../dashboard.md#the-pages). The records of a schema, under **Structure**
in Settings, take the two times and mark each record with what happened to it since. The
graph explorer shows, under its date, that the graph is today's filtered by that date,
with the coverage sentence of the walk or path shown.
