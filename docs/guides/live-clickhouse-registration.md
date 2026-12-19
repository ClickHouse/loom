# Register another ClickHouse for live reads

A live source is another ClickHouse database that agents read at request time. A namespace
admin registers it with a host, a database user and that user's password. Loom checks the
host, the login and that the user can only read before it stores anything, checks again on
a schedule, seals the password at rest and never returns it. The operations are
experimental.

## Before you register

Loom connects to the host over HTTPS on port 8443 by default. Plain HTTP is accepted only
to a loopback address.

The host must resolve to public addresses. A host on a private network (RFC 1918 or unique
local addresses) or on loopback is accepted only when the operator lists it in
`LOOM_LIVE_PRIVATE_HOSTS`, a comma-separated list of host names or IP literals read at
startup. No host is ever reached on a link-local, multicast or instance-metadata address,
listed or not. Loom stores each host lower-case, without a trailing dot and a Unicode name
in its IDNA form, as it reads the list, so `DB.example.com.` matches a listed
`db.example.com` and names the same target.

Under `outbound_hosts_mode` `enforce`, list the host in `outbound_hosts_allowlist` first
([outbound hosts](../architecture/security.md#outbound-hosts)).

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
- Statement parameters are visible in the target's `system.query_log` and
  `system.processes` to anyone who can read them there.

## Register the source

With the password in the variable `LOOM_LIVE_PASSWORD`, send the body on standard input,
so the password stays off the command line:

```bash
jq -n '{name: "events", host: "db.example.com", login: "loom_live_reader",
        objects: ["analytics.events"], credential: env.LOOM_LIVE_PASSWORD}' \
  | loom call live.source.add --namespace analytics --data -
```

Loom then runs the checklist. Each failing item reads one fixed sentence and, where one
exists, the statement that fixes it; the database's own error text is never shown or
logged.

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

Item 12, `golden`, runs when an operation is approved: each approved operation returns its
declared columns.

`LOOM_CH_PROFILE_LIVE` holds the operator's own profile for live reads, created on each
target, for instance one that sets a workload or a priority
(`CREATE SETTINGS PROFILE live_work SETTINGS workload = 'live', priority = 5`). Live reads
run on the registration's host, never on Loom's own ClickHouse.

A failing check answers 422 with `reason` `checklist` and `checks`, one entry for each
item that ran, and stores nothing. The whole run is bounded at 40 seconds (`reason`
`check_timeout`). A passing run stores each object's columns, keys and comments; a row
count only for an object in `attested_objects`, since a row policy may hide rows.

A passing source reads `check_state: pending` until an operation is approved for it.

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
loom call live.source.check --namespace analytics --data '{"name": "events"}'
```

A run cut at 40 seconds changes only when it ran, and answers 422 `check_timeout` with
the time the last passing run stands until.

### Change, rotate or remove it

- A re-add changes a source: every field you leave out keeps its stored value, and a
  field you set to null takes its default (port 8443, database `default`). A re-add
  without `credential` may change `objects`, `limits`, `cluster_reads` and the
  declarations, but not the host, port, TLS, login or replica hosts: send the credential
  again to change where or as whom the source connects. Every re-add raises the source's
  `generation`.
- `live.source.rotate` replaces the password, and optionally the login. Loom logs in with
  the new one first; a failed check keeps the old password.
- `live.source.remove` without `apply` says what it would remove; with `apply` it removes
  the source and its stored password. A source added again under the name starts afresh.

At most `live_sources_max_per_namespace` sources (50 by default) live in one namespace.

## Where to use it

- `live.source.add` ([reference](../reference/operations/live.md#livesourceadd)): register
  or change a source with `loom call live.source.add`. Not served over MCP: the call
  carries a credential.
- `live.source.rotate` ([reference](../reference/operations/live.md#livesourcerotate)):
  replace the password with `loom call live.source.rotate`. Not served over MCP: the call
  carries a credential.
- `live.source.remove` ([reference](../reference/operations/live.md#livesourceremove)):
  remove a source with `loom call live.source.remove`. Not served over MCP: a person
  removes a live source.
- `live.source.list` ([reference](../reference/operations/live.md#livesourcelist)): list
  the namespace's sources with `loom call live.source.list`, or over MCP through `loom_op`.
  A namespace admin also sees each source's connection details and checks.
- `live.source.check` ([reference](../reference/operations/live.md#livesourcecheck)): run a
  source's checklist again now with `loom call live.source.check`, or over MCP through
  `loom_op`.
