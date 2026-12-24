# Register a Postgres database for live reads

A live source can be a Postgres database that agents read at request time. A namespace
admin registers it with a host, a database, a role and that role's password. Loom checks
the host, the login and that the role can only read before it stores anything, checks
again on a schedule, seals the password at rest and never returns it. Each call runs one
statement in a read-only transaction, which Loom rolls back, and the connection is reset
before its next call. The operations are experimental.

## Before you register

Loom connects to port 5432 by default, with TLS 1.2 or later, and checks the server's
certificate against the system's roots and the registered host name. A plain connection
is accepted only to loopback addresses, at the checks and at every later connection:
while the host of a source registered with `secure: false` resolves to another address,
its calls read `unavailable: registration_refused` and a check fails item 2. The host is
vetted as a ClickHouse source's is: public addresses only, unless the operator lists it in
`LOOM_LIVE_PRIVATE_HOSTS`, and the outbound host allowlist under `enforce`
([before you register](live-clickhouse-registration.md#before-you-register)).

Connect Loom to the database server itself, or to a proxy that keeps one server
connection per client connection. A proxy that pools by transaction or by statement can
hand the connection to another client between Loom's statement and its reset.

## Prepare the role

Create a role for Loom alone, read-only, with a statement timeout and a connection limit
of its own:

```sql
CREATE ROLE loom_live_reader LOGIN PASSWORD '<password>' CONNECTION LIMIT 16;
ALTER ROLE loom_live_reader SET default_transaction_read_only = on;
ALTER ROLE loom_live_reader SET statement_timeout = '60s';

GRANT USAGE ON SCHEMA public TO loom_live_reader;
GRANT SELECT ON public.orders, public.order_items TO loom_live_reader;

-- Before Postgres 15, every role may create objects in the public schema:
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
```

- The connection limit must be 1 to 32. A limit of 0 refuses every new login, the
  check's too, but leaves open the sessions that logged in before it. A check that finds
  one of them idle in its process's pool runs on it and fails item 12 with its fix;
  without one, an add, a rotate, an approval or a check answers 503
  `connections_in_use` until the limit is raised. Each Loom process keeps up to the
  source's `limits.max_in_flight` connections and closes one left unused for a minute,
  and the role's limit caps the connections of every process together. Set the limit, or the
  source's `max_in_flight`, so that the processes' pools together leave one connection
  free for a check's login: a rotate logs in with the new password, and no pooled
  connection can stand in for it. A call the limit refuses reads `skipped: budget`, and
  the source's breaker stays closed. A check whose login the limit refuses runs on an idle
  connection of its process's pool for the same login and password, at an address the host
  still resolves to, when the process holds one. That connection judges the role but not
  its login: a failing item refuses as usual, a scheduled check keeps the login's last
  passing result and does not renew the passing check, or stores nothing when the login
  has no passing result, and an add or a rotate stores nothing and answers 503 with
  `reason` `connections_in_use`. With no idle connection, the check does not run: an add,
  a rotate, an approval or `live.source.check` answers 503 with `reason`
  `connections_in_use` and stores nothing, and the scheduled check tries again on the
  worker's next pass.
- Set `default_transaction_read_only` and `statement_timeout` on the role, on the role in
  the database (`ALTER ROLE ... IN DATABASE ...`) or on the database. The checklist reads
  them from what is stored there, the most specific first, as every new login applies
  them, so a default set only in the server's configuration does not count, and the
  checklist judges a change at once, even on a pooled connection that logged in before it.
  That connection keeps its own login's values until it closes, which a pool that stays
  busy does not do. The timeout must be above 0 and at most the source's
  `limits.max_execution_s`. A session can turn the read-only default off: what refuses
  writes is the role's privileges and the `BEGIN READ ONLY` every call runs in.
- The role holds none of `SUPERUSER`, `BYPASSRLS`, `CREATEROLE`, `CREATEDB` and
  `REPLICATION`, and is a member of none of `pg_read_server_files`,
  `pg_write_server_files`, `pg_execute_server_program`, `pg_read_all_data`,
  `pg_write_all_data`, `pg_signal_backend`, `pg_checkpoint`, `pg_create_subscription` and
  `pg_maintain`.
- The role can switch to no other role. `SET ROLE` runs inside a read-only transaction,
  and a role switched to brings privileges and attributes the checklist, which reads the
  login's own and those it inherits, never judges. Grant the privileges to the login
  itself. From Postgres 16, `GRANT <group> TO loom_live_reader WITH SET FALSE` lends the
  login a group's privileges, which the other items then judge, without the switch.
- A privilege the role holds through `PUBLIC` or another role counts as its own. The
  checklist names the table and the privilege, and its statement revokes it from the
  login: revoke it from the role that holds it instead.
- An extension can open a connection to another server, which a read-only transaction
  does not bind: revoke `EXECUTE` on the `dblink` functions and `USAGE` on each foreign
  server from `PUBLIC` and from the role.
- The server's own logs (with `%a` in `log_line_prefix`) and `pg_stat_activity` name
  Loom's sessions by `application_name` `loom-live`, the logs with the parameters where
  the server logs them, and `pg_stat_statements` counts Loom's statements under the
  role.

## Register the source

With the password in the variable `ORDERS_PW`:

```bash
loom live source add --namespace shop --name orders --engine postgres host=db.example.com \
  database=app login=loom_live_reader 'objects:=["public.orders","public.order_items"]' \
  --credential-env ORDERS_PW
```

`database` is required, and `objects` lists the `<schema>.<table>` tables and views the
source may read (up to 256). The port defaults to 5432. `required_filters`,
`value_columns`, `attested_objects`, `cluster_reads` and `replica_hosts` are ClickHouse's
and are refused. The password options work as for a ClickHouse source
([register the source](live-clickhouse-registration.md#register-the-source)). The
database decides which tables a connection sees, so a re-add that changes it moves the
source, as another host does: send the password again, and the active spec waits for
approval there.

Loom then runs the checklist on one connection, in a read-only transaction that rolls
back, each statement bounded at 10 seconds. Each failing item reads one fixed sentence,
what failed and the statements that fix it, every name quoted; the database's own error
text is never shown or logged. The command prints each failing item as
`failed: <item>: <sentence>`, then what failed and `run: <statement>`, and exits 1.

| Item                          | What must hold                                                                                                                                                    | Fix when it fails                                                                      |
| ----------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------- |
| 1 `host`                      | The host resolves to an address Loom may reach.                                                                                                                   | List a private host in `LOOM_LIVE_PRIVATE_HOSTS`.                                      |
| 2 `tls`                       | `secure` is true unless every address the host resolves to is loopback.                                                                                           | Send `secure: true`.                                                                   |
| 3 `login`                     | The server accepts the login over TLS with a certificate valid for the host; a refused login, a certificate and an unreachable host each read their own sentence. | Check the login, the password and the certificate.                                     |
| 4 `pg_read_only_default`      | The `default_transaction_read_only` stored for the role or the database is on.                                                                                    | `ALTER ROLE "<login>" SET default_transaction_read_only = on;`                         |
| 5 `pg_role_attributes`        | The role holds no attribute that bypasses privileges.                                                                                                             | `ALTER ROLE "<login>" NOSUPERUSER ...;`                                                |
| 6 `pg_listed_roles`           | The role is a member of no role listed above and can switch to no other role.                                                                                     | `REVOKE <role> FROM "<login>";`                                                        |
| 7 `pg_write_privileges`       | The role holds no table privilege that writes, no column `INSERT`, `UPDATE` or `REFERENCES`, and no sequence `UPDATE`.                                            | `REVOKE <privilege> ON <table> FROM "<login>";`                                        |
| 8 `pg_select_outside_objects` | The role reads no table or column of a table outside `objects`.                                                                                                   | `REVOKE SELECT ON <table> FROM "<login>";`                                             |
| 9 `pg_schema_create`          | The role creates nothing, in any schema or in the database.                                                                                                       | `REVOKE CREATE ON SCHEMA <schema> FROM PUBLIC, "<login>";`                             |
| 10 `pg_other_hosts`           | The role can use no foreign server and run no `dblink` function.                                                                                                  | `REVOKE EXECUTE ON FUNCTION <function> FROM PUBLIC, "<login>";`                        |
| 11 `pg_statement_timeout`     | The `statement_timeout` stored for the role or the database is above 0 and at most `limits.max_execution_s`.                                                      | `ALTER ROLE "<login>" SET statement_timeout = '60s';`                                  |
| 12 `pg_connection_limit`      | The role's connection limit is 1 to 32 (-1, none, fails); leave one connection beyond what every Loom process's pool may hold.                                    | `ALTER ROLE "<login>" CONNECTION LIMIT 16;`                                            |
| 13 `pg_objects`               | Each table in `objects` exists and the role reads it, or some of its columns, with `USAGE` on its schema.                                                         | `GRANT USAGE ON SCHEMA <schema> TO "<login>";` `GRANT SELECT ON <table> TO "<login>";` |

Item 14, `golden`, runs when a namespace admin approves a spec. A subject lists the first
ten entries that fail and how many more there are. A passing run stores, for each table,
the columns the role reads with their types, primary key and comments, from which Loom
writes the source's
[schema cards](live-clickhouse-registration.md#schema-cards). The schedule, rotation and
removal work as for a ClickHouse source
([checks on a schedule](live-clickhouse-registration.md#checks-on-a-schedule)).

## Named operations

A Postgres spec is written as a ClickHouse one is
([write the spec](live-clickhouse-registration.md#write-the-spec)), with these
differences:

- The body is `sql`: one `SELECT`, `WITH`, `VALUES` or `TABLE` statement, with no comment
  after a closing `;`. No `view` or `endpoint` body is served.
- A placeholder is `$1` to `$n`, the operation's parameters in declared order: `$1` is the
  first declared parameter. Each parameter is used. A `$1` inside a string, a quoted name
  or a comment is not a placeholder.
- A value binds as its type: a string or an enum as text, an int, a float, a bool, a
  datetime as a time with its zone (compare it with a `timestamptz`, or write
  `$1::timestamptz`), a duration as an `interval`, and an array as an array.
- `columns` gives each column's name and its type as the server names it: `int4`, `int8`,
  `text`, `varchar`, `numeric`, `bool`, `timestamptz`, and an array's with `[]`, such as
  `int4[]`.

```json
{
  "id": "order",
  "kind": "get",
  "title": "One order",
  "description": "An order and its note, by the order's id.",
  "sql": "SELECT id, note FROM public.orders WHERE id = $1",
  "params": [{ "name": "id", "type": "int", "required": true, "description": "The order's id." }],
  "columns": [
    { "name": "id", "type": "int4" },
    { "name": "note", "type": "text" }
  ],
  "golden_params": { "id": 1 }
}
```

Approval runs item 14 on one connection, in a read-only transaction that rolls back, each
statement bounded at 10 seconds: each operation's statement is prepared, the columns it
returns are compared with `columns`, and it runs with its golden parameters to its first
row. A failing check names the operation and, for a column mismatch, the first column that
differs ("column note: the target reports text, the spec declares varchar"). The approval
connects as a call does: a plain connection of a host that resolves off loopback fails
item 2, and one cut at the approval's deadline names the operation it did not finish.

## Ad hoc SQL

The switches are a ClickHouse source's
([ad hoc SQL](live-clickhouse-registration.md#ad-hoc-sql)). The guard reads the statement
as Postgres reads it: a backslash in a string is a character, `E''` strings take backslash
escapes, and dollar quotes and nested block comments are found first. The text must be one
statement (one trailing `;` is allowed) that starts with `SELECT`, `WITH`, `VALUES` or
`TABLE`, with no `$n` placeholder; any other start is refused as `pg_leading_keyword`.

The role and the read-only transaction are the boundary: a `WITH` that deletes passes the
guard, and the server refuses it (`upstream_error`, class `access_denied`). A Postgres
call has no estimate (`estimable: false`), and nothing checks the statement's plan.

Every ad hoc reader of a source shares its one role, and a role may read the statements
of its own sessions in `pg_stat_activity`, with their values, and end those sessions,
without any grant. A reader could read other callers' statements, or end every Loom
session of the role, the checks and the named operations' calls included. The guard
refuses, as `pg_refused_name`, a statement that names `pg_stat_activity`,
`pg_stat_get_activity`, a `pg_stat_get_backend_` function, `pg_cancel_backend` or
`pg_terminate_backend`, or a function that runs a query written in a string or reads a
table named in one (`query_to_xml`, `table_to_xml`, `cursor_to_xml`, `schema_to_xml` and
`database_to_xml` with their variants, `ts_stat` and `ts_rewrite`). That list is a second
line, not a boundary: turn ad hoc SQL on only for readers trusted with the other callers'
statements and the source's availability. The guard reads a `U&"…"` name with its Unicode
escapes, and refuses as `syntax` one whose `UESCAPE` is not a string of one plain
character.

## Each call

- One statement through the extended protocol, which the server refuses when it holds
  more than one command, inside `BEGIN READ ONLY`. The transaction is rolled back whatever
  the statement did, and the connection runs `DISCARD ALL` before its next call, or is
  closed: no setting, prepared statement, temporary table, advisory lock or listener a
  call leaves reaches another.
- At the call's deadline the driver asks the server to cancel the statement, and the call
  answers `cut_off: deadline` with `stats.cancel_confirmed` null. The role's
  `statement_timeout` bounds a statement whose cancel does not arrive.
- A lost connection, and the server's own failure whatever the statement was, run the
  call once more when time is left: a session that a shutdown, a crash or an operator
  ended (SQLSTATE class 57 but the statement timeout), a system or I/O error (class 58)
  and corrupted data or index (`XX001`, `XX002`).
- An ad hoc statement's other error that the server answered with a SQLSTATE, its end at
  the role's `statement_timeout` included, leaves the source's breaker closed, so a
  reader's statements never pause the source's operations. A cut at the call's deadline,
  which no cancel confirms, a lost connection, the server's own failure and a connection
  that did not open still count: they are how a server that stopped answering reads.
- A failure answers `upstream_error` with the class of its SQLSTATE: `access_denied` for
  a refused login, a missing privilege or a write in the read-only transaction,
  `unknown_identifier` for an unknown table, column or function, `timeout` for a cancelled
  statement, `limit` for a resource the server ran short of, and `other` for anything else.

## From the dashboard

**Add live source** on the Library → Sources → **Live** tab takes **Engine**: Postgres
shows the database, the tables as `schema.table` and the limits, and leaves out
ClickHouse's own fields. A failing checklist lists each item with what failed and the
statements that fix it
([from the dashboard](live-clickhouse-registration.md#from-the-dashboard)).
