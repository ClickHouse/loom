# Register another ClickHouse for live reads

A live source is another ClickHouse database that agents read at request time. A namespace
admin registers it with a host, a database user and that user's password. Loom checks the
host, the login and that the user can only read before it stores anything, checks again on
a schedule, seals the password at rest and never returns it. The operations are
experimental.

## Before you register

Loom connects to the host over HTTPS on port 8443 by default. Plain HTTP is accepted only
to loopback addresses, at the checks and at every later connection: while the host of a
source registered with `secure: false` resolves to another address, its calls read
`unavailable: registration_refused` and a check fails item 2. A replica host that does
gets no kill, and an approval or the next re-check fails item 2.

The host must resolve to public addresses. A host on a private network (RFC 1918 or unique
local addresses) or on loopback is accepted only when the operator lists it in
`LOOM_LIVE_PRIVATE_HOSTS`, a comma-separated list of host names or IP literals read at
startup. No host is ever reached on a link-local, multicast or instance-metadata address,
listed or not. Loom stores each host lower-case, without a trailing dot and a Unicode name
in its IDNA form, as it reads the list, so `DB.example.com.` matches a listed
`db.example.com` and names the same target.

Under `outbound_hosts_mode` `enforce`, list the host in `outbound_hosts_allowlist` first
([outbound hosts](../architecture/security.md#outbound-hosts)). Once a source's spec is
approved, its hosts are listed for the live calls of its org without the allowlist, so
turning `enforce` on later keeps it serving
([approved live hosts](../architecture/security.md#approved-live-hosts)). With
`outbound_hosts_implicit` false an approval lists no host: a source's host that
`outbound_hosts_allowlist` does not name is reported under `report` and refused under
`enforce`.

## Prepare the user on the target

Create a user for Loom alone, read-only, with its limits pinned. With `readonly = 1` the
user can change no setting except those marked `CHANGEABLE_IN_READONLY`, within their
bounds:

```sql
CREATE SETTINGS PROFILE loom_live SETTINGS
    readonly = 1, allow_ddl = 0,
    max_execution_time = 60 MAX 60 CHANGEABLE_IN_READONLY,
    max_memory_usage = 10000000000,
    max_result_rows = 100000, result_overflow_mode = 'throw',
    max_rows_to_read = 1000000000, read_overflow_mode = 'throw',
    timeout_overflow_mode = 'throw',
    cancel_http_readonly_queries_on_client_close = 1,
    log_comment CHANGEABLE_IN_READONLY,
    date_time_output_format CHANGEABLE_IN_READONLY;
-- On a server of 26.9 or later, Loom also sends the admission wait:
ALTER SETTINGS PROFILE loom_live ADD SETTINGS workload_admission_timeout_ms CHANGEABLE_IN_READONLY;

CREATE USER loom_live_reader IDENTIFIED WITH sha256_password BY '<password>'
    SETTINGS PROFILE 'loom_live';

CREATE QUOTA loom_live KEYED BY client_key, user_name
    FOR INTERVAL 1 minute MAX queries = 600, read_rows = 10000000000
    TO loom_live_reader;

GRANT SELECT ON analytics.events TO loom_live_reader;
GRANT SELECT ON system.processes TO loom_live_reader;
CREATE ROW POLICY loom_live_own ON system.processes
    FOR SELECT USING user = currentUser() TO loom_live_reader;
```

- `readonly = 2` with the same constraints also works: the user may then set any setting
  the constraints leave open, so pin each limit with `CONST` or a `MAX`.
- Never mark `readonly` itself `CHANGEABLE_IN_READONLY`: the user could then turn it off.
  `log_comment`, `date_time_output_format` and `max_execution_time` must be changeable,
  because Loom sends them with every statement; on a server of 26.9 or later, so must
  `workload_admission_timeout_ms`.
- The `throw` overflow modes make a statement past a limit fail rather than return a cut
  result, and `cancel_http_readonly_queries_on_client_close` stops a statement once Loom
  gives up on it.
- The quota must bound both the statements and what they read. It counts each client key
  apart, and the user's statements together when no client key is sent.
- Grant `SELECT` on each table or view the source lists in `objects`, and on
  `system.processes`, where the row policy shows the user its own statements only. When
  the server sets `users_without_row_policies_can_read_rows = false`, give the other users
  of `system.processes` a permissive policy too, or they read no rows.
- A `readonly = 1` user cannot read a view whose definer reads a remote table: grant the
  underlying table, or use `readonly = 2`.
- A statement still running at its call's deadline is killed by its query id
  ([deadlines](../features/live-queries.md#deadlines-and-cancel)). From 26.10 a user may
  kill its own statements with no grant; on an earlier server the kill needs the `SELECT`
  on `system.processes` above, and without it each cancel reads unconfirmed.
- Statement parameters are visible in the target's `system.query_log` and
  `system.processes` to anyone who can read them there.

## Register the source

With the password in the variable `LOOM_LIVE_PASSWORD`, name the variable, so the password
stays off the command line:

```bash
loom live source add --namespace analytics --name events host=db.example.com \
  login=loom_live_reader 'objects:=["analytics.events"]' --credential-env LOOM_LIVE_PASSWORD
```

`--credential-file <path>` reads the password from a file, and `--credential-file -` from
standard input. The command takes the password from nowhere else: `--credential` or a
`credential=` field exits 2 and sends nothing. So does any argument that is no option of
the command and no field of `live.source.add`, a misspelt one included, since it may be
the password; the refusal does not show it. No output or log line holds the password.
Every other field of `live.source.add` is a `name=text` or `name:=json` field after the
flags. Through the API or an SDK the password is the `credential` field.

Loom then runs the checklist. Each failing item reads one fixed sentence and, where one
exists, the statement that fixes it; the database's own error text is never shown or
logged. The command prints each failing item as `failed: <item>: <sentence>`, then what
failed and `run: <statement>`, and exits 1.

| Item              | What must hold                                                                                                                                                                                                                                                                             | Fix when it fails                                                    |
| ----------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------- |
| 1 `host`          | The host and each replica host resolve to an address Loom may reach (the item names the reason, never the address).                                                                                                                                                                        | List a private host in `LOOM_LIVE_PRIVATE_HOSTS`.                    |
| 2 `tls`           | `secure` is true unless every address is loopback.                                                                                                                                                                                                                                         | Send `secure: true`.                                                 |
| 3 `login`         | The target accepts the login; a refused login, an unreachable host and any other failure each read their own sentence.                                                                                                                                                                     | Check the login and the password.                                    |
| 4 `readonly`      | `readonly` is 1 or 2, and a statement setting it to 0 is refused.                                                                                                                                                                                                                          | `ALTER USER <login> SETTINGS readonly = 1 CONST`                     |
| 5 `ddl`           | `allow_ddl` is 0.                                                                                                                                                                                                                                                                          | `allow_ddl = 0 CONST` in the user's settings profile                 |
| 6 `limits`        | `max_execution_time`, `max_memory_usage`, `max_rows_to_read` or `max_bytes_to_read`, and `max_result_rows` or `max_result_bytes` are above 0 and cannot be raised; the three overflow modes are `throw` and cannot be set to `break`; `cancel_http_readonly_queries_on_client_close` is 1. | Pin each named setting in the user's settings profile.               |
| 7 `grants`        | The user holds only `SELECT` and `SHOW` access (`REMOTE` too with `cluster_reads`), every granted role is a default role with no admin option, and `system.processes` is either not granted or under a row policy.                                                                         | `REVOKE`, `SET DEFAULT ROLE ALL TO <login>`, or the row policy above |
| 8 `quota`         | A quota interval bounds the user's statements, and one bounds what they read.                                                                                                                                                                                                              | `CREATE QUOTA` as above                                              |
| 9 `sent_settings` | The user may change every setting Loom sends, and one statement sending them at Loom's values runs.                                                                                                                                                                                        | `CHANGEABLE_IN_READONLY` on each named setting                       |
| 10 `objects`      | Each table or view in `objects` answers a read of no rows and is listed in `system.tables` or `system.columns`.                                                                                                                                                                            | `GRANT SELECT ON <db>.<table> TO <login>`                            |
| 11 `profile`      | Only when `LOOM_CH_PROFILE_LIVE` names a settings profile: the user has it enabled, directly or inherited (`enabledProfiles()`).                                                                                                                                                           | `INHERIT '<profile>'` in the user's settings profile                 |

Item 12, `golden`, runs when a namespace admin approves a spec
([named operations](#named-operations)): each operation's golden parameters return its
declared columns.

`LOOM_CH_PROFILE_LIVE` holds the operator's own profile for live reads, created on each
target, for instance one that sets a workload or a priority
(`CREATE SETTINGS PROFILE live_work SETTINGS workload = 'live', priority = 5`). Live reads
run on the registration's host, never on Loom's own ClickHouse.

A failing check answers 422 with `reason` `checklist` and `checks`, one entry for each
item that ran, and stores nothing. The whole run is bounded at 40 seconds (`reason`
`check_timeout`). A passing run stores each object's columns, keys and comments; a row
count only for an object in `attested_objects`, since a row policy may hide rows. The
same list decides whether a call's [estimate](../features/live-queries.md#estimates-and-ceilings)
shows its counts: for a view operation, list the view and each table it reads.

A passing source reads `check_state: pending` until a namespace admin approves its spec.

### Checks on a schedule

The `live_registration_check` worker runs items 1 to 11 again for each source whose last
run is `live_registration_recheck_s` old (an hour by default), with the stored password;
the `golden` item keeps what approval found. A failing run sets `check_state: refused`,
keeps the time and the stored objects of the last passing run, and posts a notice into the
namespace's reminder inbox, if it names one, once a day while the source stays refused. A
source serves for `live_registration_check_max_age_s` (two hours by default) after its last
passing run; past it, or while refused or pending, its calls read
`unavailable: registration_refused`.

`live.source.list` shows each source's `serving` (`ready`, `pending`, `refused` or
`stale`) and `check_expires_at`. After a fix, run the checklist at once:

```bash
loom live source check --namespace analytics --name events
```

It prints `<name>: <serving>` and each failing item, and exits 1 while an item fails.
`loom live source list --namespace analytics` prints each source with its engine, its
`serving` state and how long ago its checks last passed (when they expired, for a `stale`
source), then each operation's probe state:

```text
events  clickhouse  ready  last passing check 3h ago
  db.example.com  loom_live_reader
  analytics/events/errors_by_service  probe ok
```

A run cut at 40 seconds changes only when it ran, and answers 422 `check_timeout` with
the time the last passing run stands until.

The same worker probes each approved operation with its golden parameters every
`source_probe_interval_seconds` (five minutes by default). A table, column or grant that
changes under an approved spec shows as the operation's `probe_state: failing` with a
`probe_reason`, in `live.source.list` and on the source's catalogue card; the source and
its other operations keep serving, and the namespace's reminder inbox, if it names one,
gets one notice a day that names the failing operations
([probes](../features/live-queries.md#probes)). Choose golden parameters that answer well
inside 60 seconds.

### Change, rotate or remove it

- A re-add changes a source: every field you leave out keeps its stored value, and a
  field you set to null takes its default (port 8443, database `default`). A re-add
  without `credential` may change `objects`, `limits`, `cluster_reads`, the declarations
  and `ad_hoc_sql`, but not the host, port, TLS, login or replica hosts: send the credential
  again to change where or as whom the source connects. Every re-add raises the source's
  `generation`.
  `loom live source add` with only the fields to change, and no credential option, sends
  no credential.
- `live.source.rotate` replaces the password, and optionally the login. Loom logs in with
  the new one first; a failed check keeps the old password.
  `loom live source rotate --namespace analytics --name events --credential-file -` reads
  the new one from standard input.
- `live.source.remove` without `apply` says what it would remove; with `apply` it retires
  the source's [schema cards](#schema-cards), which the answer's `cards_retired` counts,
  then removes the source and its stored password. A card under a legal hold stays, and
  the answer's `cards_kept` counts it, as a dry run counts those a hold would keep; once
  the hold is released, send the applied remove again to retire it. A card kept while the
  legal holds could not be read is counted too, and the `summary` says so: send the
  applied remove again later. A source added again under the name starts afresh.
  `loom live source remove --namespace analytics --name events` prints the answer's
  `summary`, the sentence of what it would remove, and the command that removes it, which
  adds `--confirm events`. For a name no source holds, it offers that command only when a
  card left under the name would be retired, and it exits 1 when none would be, or, with
  `--confirm`, when none was.

At most `live_sources_max_per_namespace` sources (50 by default, 1,000 at most) live in one
namespace.

### Environment tier

A source may name the environment it belongs to: `tier` is `production`, `staging` or
`development`, and a source without one takes the deployment's (`LOOM_ENVIRONMENT_TIER`).
An add whose tier differs from the deployment's is refused with 422 `tier_mismatch`, which
names both tiers, before the checklist contacts the target, unless it carries
`tier_override_reason`: the namespace admin's reason is stored with who gave it and when,
and binds to that pair of tiers. A re-add without `tier` keeps the stored tier and its
override; `tier: ""` takes the deployment's.

```bash
loom live source add --namespace analytics --name events host=ch.example.com \
    login=loom_reader 'objects:=["logs.events"]' --credential-file - \
    --tier production --tier-override-reason "read-only replica for load tests"
```

A source whose tier differs from the deployment's with no override for the pair, after a
change of `LOOM_ENVIRONMENT_TIER` for instance, serves no call: each reads
`unavailable: tier_mismatch` and Loom sends the target nothing, no check included, and a
check, a rotate or an approval is refused until the tier is set. `live.source.list` shows each
source's `tier` and `tier_check` (`unchecked` while the deployment names no tier,
`inherited`, `match`, `override` or `mismatch`), the override's reason to namespace admins
only. `loom live source list` prints each source's tier followed by its check's state
unless that is `match`, so `tier staging (inherited)`, a source that takes the deployment's
tier and that a tier change does not hold, reads apart from `tier staging`. A source that
does not match reads `not serving`, and a `TIER` line after the list gives the command that
sets its tier. That command is a re-add with
`--tier` and no credential option: it sends only the tier, so every other field keeps its
stored value, and a source another change reached first is refused with nothing stored.

```bash
loom live source add --namespace analytics --name events --tier inherit
```

An override binds to the deployment's tier as well: two deployments of different tiers
that share one store read the same row, so register one source per deployment.

## Named operations

Agents call a live source through the named operations of its spec. A namespace admin sets
the spec, Loom checks it and answers its digest, and the spec serves once an admin
approves that digest.

### Write the spec

A spec holds the source card's `description`, card text for allowed tables in `cards`,
and up to 64 `operations`. This operation counts each service's errors in a time window:

```json
{
  "description": "Error events of the example services, one row per logged error.",
  "cards": {
    "analytics.errors": {
      "description": "One row per error event, by service and time.",
      "columns": { "service": "The service that logged the error." }
    }
  },
  "operations": [
    {
      "id": "errors_by_service",
      "title": "Errors by service",
      "description": "How many errors each service logged in a time window, the most first.",
      "tags": ["topic:errors"],
      "sql": "SELECT service, count() AS n\nFROM errors\nWHERE ts >= {start:DateTime64(3)} AND ts < {end:DateTime64(3)}\n  AND ({service:Nullable(String)} IS NULL OR service = {service:Nullable(String)})\nGROUP BY service\nORDER BY n DESC",
      "params": [
        {
          "name": "start",
          "type": "datetime",
          "required": true,
          "pair": "end",
          "max_range_s": 86400,
          "description": "The window's start, included."
        },
        {
          "name": "end",
          "type": "datetime",
          "required": true,
          "pair": "start",
          "description": "The window's end, excluded."
        },
        {
          "name": "service",
          "type": "string",
          "max_length": 128,
          "narrows": true,
          "description": "One service's errors only."
        }
      ],
      "columns": [
        { "name": "service", "type": "String" },
        { "name": "n", "type": "UInt64" }
      ],
      "golden_params": { "start": "now-1h", "end": "now" },
      "ingestion_lag_s": 300
    }
  ]
}
```

Each operation has:

- `id`, lower-case and unique in the spec, and not `adhoc`, which names ad hoc
  statements in the source's query log and in the audit; and `kind`: `query` (the
  default), `get`, `status` or `search`.
- `title`, `description` and `tags`: the card an agent reads. Loom lints them, and each
  parameter's `description`, as it lints a catalog card: a text that names an operation,
  tells an agent what to do or links anywhere is refused with `description_lint`.
- One body. `sql` is one `SELECT` or `WITH` statement with no `SETTINGS` or `FORMAT`
  clause and no comment after a closing `;`. `view` names a parameterized view,
  `<db>.<view>`, which Loom calls with each parameter in declared order:
  `SELECT * FROM <db>.<view>(start = {start:DateTime64(3)})`.
  An `endpoint` operation is not served and is refused.
- `params`, each with a `type`: `string`, `int`, `float`, `bool`, `datetime`, `duration`,
  `enum`, `array_string` or `array_int`. `min` and `max` bound a number or a duration in
  seconds, `max_length` and `pattern` a string, and `values` lists an enum's values. A
  time range is two `datetime` parameters that name each other in `pair`; `max_range_s`
  on the first bounds the span, and the source's `limits.max_range_s` bounds it too.
  A call must send the first of the pair, the range's start, so `required: false` on it
  has no effect. A call that leaves out the end reads up to now
  ([time ranges](../features/live-queries.md#time-ranges)).
- `columns`: each column the statement returns, in order, with its type exactly as the
  target reports it.
- `golden_params`: the values item 12 binds when the spec is approved, under a call's
  rules. They give a range's start, or the spec is refused with "the golden parameter
  `<start>` does not bind". Give the start as a relative time, such as `now-1h`, or give
  both ends: an absolute start with no end spans to now, so it passes approval today and
  fails a later one once that span passes the limit.
- Optionally `audience` (empty: every reader of the namespace; `role:writer`,
  `role:admin` or `subject:<subject>`), `cache_ttl_s`, `ingestion_lag_s`,
  `estimate_max_rows`, which must stay within the source's, and `cluster_reads`, only on a
  source registered with it.

A placeholder is `{name:Type}`:

- Each placeholder names a declared parameter, and each parameter is in a placeholder.
- Its type is one the parameter binds: `String` for a string or an enum, an `Int` or
  `UInt` type for an int, `Float32` or `Float64` for a float, `Bool` or `UInt8` for a bool,
  `DateTime`, `DateTime('<zone>')` or `DateTime64(<p>[, '<zone>'])` for a datetime,
  `Int32`, `Int64`, `UInt32`, `UInt64` or `Float64` for a duration in seconds, and
  `Array(String)` or an `Array` of a 32- or 64-bit integer type for an array.
- An optional parameter's placeholders are `Nullable(...)`, bound to `NULL` when a call
  leaves the parameter out. An optional array is never `Nullable` and is bound to `[]`.
- A call's values keep their JSON types: the string `"5"` is not an int. A datetime is
  `now`, `now-1h` or `now+2d` (units `s`, `m`, `h`, `d`, `w`), or an ISO 8601 time with
  `Z` or an offset; one without a zone is refused. A duration is a whole number of
  seconds or `30m`, bound as an integer.

Copy the column types from the target, as the registered user. The statement reads no
rows, so any values of the parameters' types give its columns:

```bash
clickhouse client --user loom_live_reader --database analytics \
  --param_start '2026-01-01 00:00:00' --param_end '2026-01-01 01:00:00' \
  --param_service '\N' \
  --query "SELECT * FROM (<the statement>) LIMIT 0 FORMAT JSONCompactEachRowWithNamesAndTypes"
```

The second line holds the types. `DateTime64(3, 'UTC')` and `DateTime64(3)` are different
types.

### Set and approve it

```bash
loom live source set-spec --namespace analytics --name events --spec-file spec.json
```

Loom checks the spec and stores it pending under its `digest`. A refused spec answers 422
with `reason` `spec_invalid` and `findings`, each naming a field path such as
`operations[0].params[1].pair`, the `operation` id it is in and a fixed sentence, and
stores nothing. The answer lists the operations approval would add, change and remove, and
in `changes` the fields that differ with their approved and new values, the audience
first; `widens_audience` marks a changed operation that may admit someone the approved one
did not. `hosts_added` lists the source's hosts that the outbound host allowlist does not
hold and approving the digest lets the org's live calls reach. Under `enforce` it is empty:
an approval adds no host then, and refuses until a platform admin lists each one. With
`outbound_hosts_implicit` false it is empty too, since an approval adds no host. A newer
spec replaces a pending one. The approved spec sent again reads `state: unchanged` and
withdraws a pending one; where its golden check does not stand, after a move to another
target, it reads `state: pending` and waits for approval there. The command prints the
digest, then each operation approval adds, changes or removes with the fields that
differ, the audience first and each statement as its own lines, before and after; then the
hosts approving it lets this live source reach, and the command that approves it:

```text
spec stored for events, waiting for approval; digest <digest>
  errors_by_service: changed, widens audience
    audience: Admins -> Every reader of this namespace
    sql before:
      SELECT service, count() AS n FROM analytics.events GROUP BY service
    sql after:
      SELECT service, count() AS n FROM analytics.events WHERE level = 'error' GROUP BY service
Approving lets this live source reach these hosts: db.example.com
approve it with `loom live source approve --namespace analytics --name events --digest <digest>`
```

`loom live source list` prints the same lines under a source whose spec waits for
approval, with who set it and when, for a namespace admin.

Approval takes the digest, never the text. It reads the pending spec back, checks it
against the source's limits as they are now, and runs item 12. A spec those limits refuse
answers `spec_invalid`, whose paths count the operations in id order, as the stored spec
holds them; each finding's `operation` names the one refused.

- Each operation's statement, bound to its golden parameters, runs as
  `SELECT * FROM (<statement>) LIMIT 0` as the registered user, at most
  `limits.max_in_flight` at once, each statement bounded at 10 seconds and the check at 60.
- The columns it returns must match the declared `columns`, names and types, in order.
- On the target, each statement's `log_comment` is `{"loom_check": 12, "op": "<id>"}` and
  its `query_id` is `loom_check_<hex>_golden`.

A failing check answers 422 with `reason` `check_failed` and the item, which names the
operation and, for a column mismatch, the first column that differs ("column ts: the
target reports DateTime64(3, 'UTC'), the spec declares DateTime64(3)"). A connection the
check cannot make fails the item of its cause instead, in that item's words: item 1 for a
host Loom may no longer reach, item 3 for a stored credential that cannot be opened or a
login that fails, which a rotate fixes. Nothing is stored, and the approved spec keeps
serving. `loom live source approve` prints the failed item as `failed: <item>: <sentence>`,
then what failed and `run: <statement>`, and exits 1. A digest other than the pending one
answers `digest_mismatch`.

A passing check activates the spec, raises the source's `generation` and answers the
source with every operation of the spec. The source is ready once items 1 to 11 and item
12 pass. Approval keeps `checked_at` and `check_ok_at`: it runs no other item, so it never
extends serving past the check age (`live_registration_check_max_age_s`). A re-add or
rotate that moves the source to another target makes the approved digest pending again,
unless another spec is pending, which stays pending: approve the pending digest to run
item 12 there, or set the approved spec again to make its digest the pending one.

`live.source.list` shows each source's approved `operations` that the caller's audience
admits, each with its `address` (`<namespace>/<source>/<operation>`), card text,
parameters, columns and last probe (`probe_state`, `probed_at`, `probe_reason`). The
answer to an add, rotate, check or approval lists every one.

A namespace admin's list also fills each source's `breaker`, `opened_at`, `outcomes_24h`,
`rate` and `pending`. Each process keeps a namespace's breaker and outcomes for 15
seconds, so a breaker that just opened can read closed for up to that long. A read that
fails leaves its columns null and is named in `degraded`: `leg_states_unread` for the
breaker and outcomes, `rate_unread` for the rate and `pending_unread` for the pending
spec.

## From the dashboard

The dashboard's Library → Sources → **Live** tab
(`/library?namespace=<namespace>&sources=open&sources_tab=live`) lists the namespace's
live sources for every reader, with each one's state and when its checks last passed. A
namespace admin also sees each source's breaker, its outcomes over 24 hours and its rate,
and does there what the commands above do:

- **Add live source** takes the host, port, database, login and password, the tables it
  may read and, under **Advanced**, the limits, replica hosts, required filters, value
  columns and **Ad hoc SQL**. A failing checklist lists each failing item with its sentence
  and the statement that fixes it, and nothing is registered. The password field empties
  as soon as the request is sent.
- **Edit** is a re-add that sends only the fields you changed, its environment tier
  among them; a tier that differs from the deployment's asks for an override reason. The
  State cell of a source held for its tier names both tiers and, to a namespace admin, how
  to set it: "Not serving: tier production does not match this staging deployment. Set
  the tier, or have a namespace admin record an override reason." Anyone else reads that
  a namespace admin sets its tier.
  **Rotate credential** replaces the password; a failing checklist keeps the old one.
- **Check** under a source's checklist runs items 1 to 11 again. The call may run for a
  minute; when it ends without an answer, the tab reads the list again before it says
  anything, since the run may have finished.
- **Set spec** takes the spec as JSON, typed or read from a file, and lists each finding of
  a refused one. The next step shows the digest, what approving it changes operation by
  operation (the audience first, each value before and after, a widened audience marked)
  and the hosts approving it lets this live source reach. **Approve spec** names the first
  12 characters of that digest and sends the whole digest shown: a spec set since then is
  refused, and the dialog reads the source again and shows the spec pending now in place of
  the refused one, or the spec form when no whole spec is pending.
- **Remove** shows the server's summary of what it would remove, then removes the source
  once its name is typed. A source removed since the list was read shows the server's
  sentence that nothing was removed, with **Close** alone.

## Schema cards

Loom writes a schema card for each table in `objects`: a knowledge document at
`live-card:<source>:<db>.<table>` in the namespace, which agents find by searching for a
column or a table ([schema cards](../features/live-queries.md#schema-cards)). Loom builds
it from what the checklist stored of the table and from the approved spec, right after an
add, a rotate and an approval, and after a scheduled check finds the tables described
differently (a row count that moved within its band is no change) or passes for a source
it refused. A refused source's cards stay as they are until a check passes. Nobody edits a
card as a document: a write, move, restore or delete at its address answers 422
`LIVE_CARD_LOCKED`, unless it stores the card exactly as it is with no change note, as
`loom rechunk` does, and no other document may name it in `replaces`. To change what it
says:

- Write a comment on the table and on each column, on the target. The card counts the
  columns that have one (`Columns with a comment: 7 of 9.`), and its description is the
  first sentence of the table's comment.
- Give the spec's `cards` an entry for the table: its `description`, and `columns` with
  the text that replaces a column's comment. Loom lints that text as it lints an
  operation's, and refuses an entry for a table outside `objects`, or for a column the
  table did not have at the last check, with `reason` `card_unknown` and the `field` it
  names. The text serves once the spec is approved.
- To list a column's values on its card, name it in `value_columns`
  (`<db>.<table>.<column>`) and attest its table in `attested_objects`: a card shows a
  table's values, and a band of its row count, only for a table whose rows no row policy
  hides. Prefer an `Enum` column, whose values come from its type with no statement sent;
  any other column's values are read from the first 100,000 rows of the table, so they are
  a sample. Choose columns that hold categories, never a column of people's names,
  identifiers or contact details: every reader of the namespace reads the card.
  `live_value_index_max_values` (1000 by default) bounds the distinct values of one
  column; a column past it is listed as not indexed.

Each value read runs as the registered user with `max_execution_time` of 10 s, its
`log_comment` `{"loom_check": 10, "part": "values"}` and its `query_id`
`loom_check_<hex>_values`.

## Ad hoc SQL

A source's readers may send statements of their own where ad hoc SQL is on
([live queries](../features/live-queries.md#ad-hoc-sql)). A namespace admin turns it on
with a re-add:

```bash
loom call live.source.add --namespace analytics --data '{"name": "events", "ad_hoc_sql": true}'
```

- The deployment's `live_sql_enabled` must be on as well. Until it is, `live.source.list`
  shows a namespace admin `ad_hoc_sql_off: "deployment"`.
- With `live_sql_approval_role` set to `org_admin`, only an org admin may turn it on: a
  namespace admin's `ad_hoc_sql: true` answers 403, unless an org admin already turned it
  on, and `live.source.list` shows a namespace admin `ad_hoc_sql_off: "role"`. Raising the
  role turns off every switch a namespace admin turned on, without a write; an org admin
  turns each on again.
- `ad_hoc_sql: false` or `null` turns it off. A re-add that leaves the field out keeps the
  switch as it is.
- A re-add or a rotate that moves the source to another host, port, TLS, login or replica
  hosts keeps the switch only for an admin who may turn it on: with `org_admin`, a
  namespace admin's move turns it off, as the move sends the spec back to approval.
- `live.source.list` shows every reader `ad_hoc_sql`, whether the source runs ad hoc SQL
  now, and a namespace admin `ad_hoc_sql_stored`, whether the source's own switch is on
  at the role the deployment asks for.

`required_filters` maps a table of `objects` to the column every ad hoc statement that
reads it must filter on, such as the column a table is partitioned by:

```bash
loom call live.source.add --namespace analytics \
  --data '{"name": "events", "required_filters": {"analytics.events": "day"}}'
```

The guard refuses a statement that reads the table without a condition on that column in
the `WHERE`, `PREWHERE` or join condition of the query that reads it.

The database user is the boundary. The guard reads each statement and the target's plan
of it, but what a statement may read is what the user's grants allow, and what it may cost
is what the user's pinned limits allow. Keep the user as
[prepared above](#prepare-the-user-on-the-target): `readonly` pinned, `SELECT` granted on
the source's tables alone, and the result, read and time limits pinned with the `throw`
overflow modes. With only `SELECT` and `SHOW` access (item 7), the user is refused every
write, every setting change past its constraints, and the `url`, `file` and `remote`
table functions and dictionary reads, guard or no guard. A plan larger than the user's
result limit is refused as `too_complex`. The guard refuses the functions that answer the
login, host and port, which `live.source.list` shows to admins only; a reader still sees
what the server tells any user, such as its version and the databases `SHOW DATABASES`
lists.

## Where to use it

- `live.source.add` ([reference](../reference/operations/live.md#livesourceadd)): register
  or change a source with `loom live source add`, or in the dashboard, Library → Sources →
  Live. Not served over MCP: the call carries a credential. `tier` and
  `tier_override_reason` set its [environment tier](#environment-tier):
  `loom live source add --name <name> --tier <tier>` with no credential option changes the
  tier alone.
- `live.source.rotate` ([reference](../reference/operations/live.md#livesourcerotate)):
  replace the password with `loom live source rotate`, or in the dashboard, Library →
  Sources → Live. Not served over MCP: the call carries a credential.
- `live.source.remove` ([reference](../reference/operations/live.md#livesourceremove)):
  remove a source with `loom live source remove`, or in the dashboard, Library → Sources →
  Live. Not served over MCP: a person removes a live source.
- `live.source.list` ([reference](../reference/operations/live.md#livesourcelist)): list
  the namespace's sources with `loom live source list`, or over MCP through `loom_op`; in
  the dashboard, Library → Sources → Live, and Health → Sources reads it for each namespace
  a namespace admin administers. Each source shows its `tier` and `tier_check`. A
  namespace admin also sees each source's connection details, checks, breaker and
  pending spec, and a tier override's reason.
- `live.source.check` ([reference](../reference/operations/live.md#livesourcecheck)): run a
  source's checklist again now with `loom live source check`, over MCP through `loom_op`,
  or in the dashboard, Library → Sources → Live.
- `live.source.set_spec` ([reference](../reference/operations/live.md#livesourceset_spec)):
  set a source's spec for approval with `loom live source set-spec`, over MCP through
  `loom_op`, or in the dashboard, Library → Sources → Live.
- `live.source.approve` ([reference](../reference/operations/live.md#livesourceapprove)):
  approve a source's spec by its digest with `loom live source approve`, or in the
  dashboard, Library → Sources → Live. Not served over MCP: a person approves a spec by
  its digest.
