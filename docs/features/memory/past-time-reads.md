---
description: Read what a memory key held at an earlier record time or about a date in the world, with a verdict and a statement of what the answer covers.
seo:
  title: Read agent memory at a past time
---

# Past-time reads

`memory.get`, `memory.get_by_id` and `memory.bulk_get` answer for another time when the
request carries a time field. The answer comes from the key's version history, not from
today's row, and says two things a plain read does not: a `verdict` for the key and a
`coverage` block for the answer as a whole.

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
the key's first write. Send both to ask what Loom believed at `known_as_of` about the
date `as_of`. `version` cannot be combined with either. `stated_dates_only: true` makes
an `as_of` read count only versions with a stated `valid_at`.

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

A `value` answer also carries:

| Field           | Meaning                                                                                                                     |
| --------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `recorded_at`   | When the version was written.                                                                                               |
| `superseded_at` | When the next version of the key was written; null when it is the newest.                                                   |
| `since`         | `current` when the key still holds this content, `changed` when it does not, `deleted` when the key has been deleted since. |
| `valid_from`    | The date the version holds from.                                                                                            |
| `valid_basis`   | Where `valid_from` comes from: `stated`, `anchor` (the event date) or `first_write`.                                        |
| `withheld`      | `refused` when the text matches a deletion: the answer names the version and omits its text.                                |

With `fields` on `memory.get` or `memory.bulk_get`, an answer for another time keeps
`verdict`, `since`, `withheld` and `coverage` beside the fields named, so a text that is
withheld, or whose key was deleted since, still says so.

## Coverage

`coverage` says what the answer rests on. `memory.bulk_get` returns one block for the whole
call and a `verdict` for each key; `missing` lists the keys with `found: false`.

| Field            | Meaning                                                                                |
| ---------------- | -------------------------------------------------------------------------------------- |
| `clock`          | `record`, `world`, or `both` when the request named both times.                        |
| `known_as_of`    | The record time read. `record_defaulted: true` when the request named none.            |
| `as_of`          | The world time asked about, or null.                                                   |
| `complete`       | True when `gaps` is empty.                                                             |
| `gaps`           | What the answer leaves out, each with a `reason`.                                      |
| `kinds`          | For memory: `level: exact`, and `retained_from` when the server reports it (below).    |
| `todays`         | What is read as of now whatever the instant asked: `access`, the caller's permissions. |
| `precision`      | The resolution of the record clock and whether the instants are `settled`.             |
| `retention_days` | The retention window in force on the namespace's memory, or null.                      |
| `valid_basis`    | On an `as_of` read, how many answers rest on each basis.                               |
| `summary`        | One sentence that states the above. The MCP result's text starts with it.              |

| Gap reason                | When it is listed                                                                                          |
| ------------------------- | ---------------------------------------------------------------------------------------------------------- |
| `before_retained_history` | The record time is older than the oldest version the namespace holds.                                      |
| `retention_window`        | A key answered `not_retained`, or the namespace is older than its retention window, so keys may have left. |
| `pending`                 | The record time is inside the settle window, or a key's history is behind its row.                         |
| `cut`                     | A key has more versions at or below the record time than one read counts.                                  |
| `date_not_stated`         | On an `as_of` read, `count` answers rest on a date the writer did not state.                               |

`retained_from` is the time of the oldest version the namespace holds. Computing it reads
the namespace's whole version range, so a server reports it only with
`LOOM_PAST_TIME_RETAINED_FROM=true`; by default it is null and the read only checks
whether the history reaches the record time, which decides `before_retained_history`
either way. A read that found a version of a key it asked for skips the check. Otherwise
the check reads the namespace's versions in key order up to the first key that held one
by the record time: one granule for a recent time, and up to the namespace's whole
version range for a time near the start of its history.

The settle window is the read timeout plus the write timeout plus 60 seconds. A record
time nearer than that answers with the `pending` gap, and a key with no version yet
answers `pending` instead of `no_recorded_assertion`.

## What a past-time read never returns

A read of the past serves nothing its writer removed since.

- **A key with no row today.** An erasure with `purge`, or the retention window, removes
  the row; its versions are not served. The key answers as one that never existed.
- **A key an erasure may reach.** While an erasure of the namespace, of a namespace list
  that names it or of the key's user is unfinished, the key answers as one that never
  existed. So does a key an erasure stamped deleted in place.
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

A key that never existed, a key of another namespace or user, and a key dropped for one
of the first two reasons, or as a `high` key past its expiry under no window, answer
alike, coverage included. `memory.history` applies the same rules: it lists a revision,
a delete aside, only where a read of that version would serve it or answer with its
marker.

## Refusals

| Code                    | When                                                                                                            |
| ----------------------- | --------------------------------------------------------------------------------------------------------------- |
| `PAST_TIME_UNSUPPORTED` | A time field on an op that has none, over HTTP or MCP. `unsupported_args` names it.                             |
| `PAST_TIME_UNSUPPORTED` | A time field with `follow`, `if_version` or `include_recall_breakdown` on `memory.get`, or with a `chunk:` key. |
| `AS_OF_AMBIGUOUS`       | `version` with `known_as_of` or `as_of`.                                                                        |
| `KNOWN_AS_OF_IN_FUTURE` | A record time after now.                                                                                        |
| `VALIDATION_FAILED`     | `stated_dates_only` with no time field.                                                                         |

A read of the past writes nothing: it counts no recall and refreshes no expiry.
`memory.bulk_get` with a time field reads each key under the identity the request names,
without the fallback to the user's other sessions that today's read applies.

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

## A client checks the coverage

Every SDK raises when a request with a time field gets an answer without `coverage`:
`PastTimeNotAnswered` in Python and TypeScript, `Loom::PastTimeNotAnswered` in Ruby,
`Error::PastTimeNotAnswered` in Rust, and an error with code `PAST_TIME_NOT_ANSWERED` in
Go, Java and .NET. A server that does not read the time fields, such as an older build
during a rolling upgrade, serves today's row and names the field in `ignored_args`; the
check keeps that row from being read as the answer for the time asked. The error is
retryable. An op whose answer has no `coverage` block, such as `memory.search` with
`as_of`, is not checked. The Java and .NET clients take the two time fields on their
typed `get` and reach every other op through their generic call.

Search and listing over another time are described in
[validity time](./writing.md#validity-time-valid_at-and-valid_to); the version list of
one key is in [history and provenance](./history-and-provenance.md#versions-memoryhistory).

In the dashboard, the **History** section of a memory reads the key at another time:
see the Memories row of [the pages](../dashboard.md#the-pages).
