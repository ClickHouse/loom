# Register another ClickHouse for live reads

A live source is another ClickHouse database that agents read at request time. A namespace
admin registers it with a host, a database user and that user's password. Loom checks the
host and the login before it stores anything, seals the password at rest and never returns
it. The operations are experimental.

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
    readonly = 1,
    max_execution_time = 60 MAX 60 CHANGEABLE_IN_READONLY,
    max_result_rows = 100000, result_overflow_mode = 'throw',
    max_rows_to_read = 1000000000, read_overflow_mode = 'throw',
    cancel_http_readonly_queries_on_client_close = 1;

CREATE USER loom_live_reader IDENTIFIED WITH sha256_password BY '<password>'
    SETTINGS PROFILE 'loom_live';

CREATE QUOTA loom_live KEYED BY client_key, user_name
    FOR INTERVAL 1 minute MAX queries = 600
    TO loom_live_reader;

GRANT SELECT ON analytics.events TO loom_live_reader;
GRANT SELECT ON system.processes TO loom_live_reader;
CREATE ROW POLICY loom_live_own ON system.processes
    FOR SELECT USING user = currentUser() TO loom_live_reader;
```

- `readonly = 2` with the same constraints also works: the user may then set any setting
  the constraints leave open, so pin each limit with `CONST` or a `MAX`.
- The `throw` overflow modes make a statement past a limit fail rather than return a cut
  result, and `cancel_http_readonly_queries_on_client_close` stops a statement once Loom
  gives up on it.
- The quota counts each client key apart, and the user's statements together when no
  client key is sent.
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

Loom then:

1. vets the host and each replica host (the item fails with the reason, never the address);
2. checks TLS: `secure` must be true unless every address is loopback;
3. logs in and reads the server's version. A refused login, an unreachable host and any
   other failure each read one fixed sentence; the database's own error text is never
   shown or logged.

A failing check answers 422 with `reason` `checklist` and `checks`, one entry for each
item that ran, and stores nothing. The whole run is bounded at 40 seconds (`reason`
`check_timeout`).

A passing source reads `check_state: pending` until an operation is approved for it.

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
