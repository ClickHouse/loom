"""The volume of a run's record of the namespaces it read (`loom.run_reads`).

`run-reads --days N` writes N days of a busy deployment's record into ClickHouse, generated
inside ClickHouse by `INSERT…SELECT` from `numbers()`, and prints the rows a day and the
compressed bytes `system.parts` reports for the table. A day's mix:

- 40,000 bot runs, each reading 5 to 10 namespaces, with its begin row;
- 20 bots, each with 24 tokens a day, each token reading for 50 delegator and audience
  keys over 10 namespaces;
- 20,000 person sessions, each reading 5 namespaces, with its begin row.

`--scale` takes a share of each count (the integration test writes a hundredth). Rows land
under an org of `--org`, which starts with `scale-`: point the harness only at a store of
its own.
"""

from __future__ import annotations

import argparse
import re
import uuid
from typing import Any, Final

from server.core.sql_literal import sql_string

BOT_RUNS: Final = 40_000
# A bot run reads from 5 to 10 namespaces.
RUN_NAMESPACES_MIN: Final = 5
RUN_NAMESPACES_MAX: Final = 10
BOTS: Final = 20
TOKENS_PER_BOT: Final = 24
KEYS_PER_TOKEN: Final = 50
NAMESPACES_PER_KEY: Final = 10
PERSON_SESSIONS: Final = 20_000
# The persons the sessions belong to.
PERSONS: Final = 5_000
NAMESPACES_PER_SESSION: Final = 5
NAMESPACES: Final = 2_000
RETENTION_DAYS: Final = 30
# The orgs `--org` takes: the harness writes only under an org of its own.
_ORG: Final = re.compile(r"scale-[a-z0-9-]+")

_COLUMNS: Final = (
    "org, run_key, kind, namespace, incarnation, audience, principal_set, family, agent, "
    "user_id, session_id, session_namespace, actor, subjects, first_read_at, expires_at"
)


def _scaled(count: int, scale: float) -> int:
    return max(1, round(count * scale))


def day_statements(org: str, day: int, scale: float = 1.0) -> list[str]:
    """The INSERT…SELECT statements of one day of the mix, `day` days back: each row read
    within the day that ends `day` days before now, so none is stamped in the future."""
    at = f"now64(3) - INTERVAL {int(day) + 1} DAY + toIntervalMillisecond(number % 86400000)"
    expires = f"toDateTime({at} + INTERVAL {RETENTION_DAYS} DAY)"
    ns = f"concat('ns', toString(cityHash64(number, {{salt}}) % {NAMESPACES}))"
    runs = _scaled(BOT_RUNS, scale)
    tokens = _scaled(BOTS * TOKENS_PER_BOT, scale)
    sessions = _scaled(PERSON_SESSIONS, scale)
    bot = f"concat('sa:bot', toString(run % {BOTS}))"
    person = f"concat('person', toString(run % {PERSONS}), '@example.com')"
    delegator = (
        f"concat('person', toString(intDiv(number, {NAMESPACES_PER_KEY}) % {KEYS_PER_TOKEN}))"
    )
    per_run, per_token = RUN_NAMESPACES_MAX, KEYS_PER_TOKEN * NAMESPACES_PER_KEY
    spread = RUN_NAMESPACES_MAX - RUN_NAMESPACES_MIN + 1

    def insert(select: str) -> str:
        return f"INSERT INTO loom.run_reads ({_COLUMNS}) {select}"

    def rows(*, key: str, kind: str, namespace: str, family: str, user: str, src: str) -> str:
        return (
            f"SELECT {sql_string(org)}, {key}, '{kind}', {namespace}, 0, '', "
            f"concat({family}, '||'), {family}, '-', {user}, '-', 'work', {family}, "
            f"arrayDistinct(arrayFilter(x -> x NOT IN ('', '-'), "
            f"[lower({user}), lower({family})])), "
            f"{at}, {expires} FROM ({src})"
        )

    bot_reads = (
        f"SELECT number, intDiv(number, {per_run}) AS run FROM numbers({runs * per_run}) "
        f"WHERE number % {per_run} < {RUN_NAMESPACES_MIN} + run % {spread}"
    )
    bot_runs = f"SELECT number, number AS run FROM numbers({runs})"
    run_key = f"concat('run:d{int(day)}-b', toString(run))"
    token_reads = (
        f"SELECT number, intDiv(number, {per_token}) AS run FROM numbers({tokens * per_token})"
    )
    token_key = f"concat('tok:d{int(day)}-', toString(run), ':', {delegator}, ':')"
    session_reads = (
        f"SELECT number, intDiv(number, {NAMESPACES_PER_SESSION}) AS run "
        f"FROM numbers({sessions * NAMESPACES_PER_SESSION})"
    )
    session_runs = f"SELECT number, number AS run FROM numbers({sessions})"
    session_key = f"concat('run:d{int(day)}-s', toString(run))"
    return [
        insert(
            rows(
                key=run_key,
                kind="begin",
                namespace="''",
                family=bot,
                user="'-'",
                src=bot_runs,
            )
        ),
        insert(
            rows(
                key=run_key,
                kind="read",
                namespace=ns.format(salt=1),
                family=bot,
                user="'-'",
                src=bot_reads,
            )
        ),
        insert(
            rows(
                key=token_key,
                kind="read",
                namespace=ns.format(salt=2),
                family=bot,
                user=delegator,
                src=token_reads,
            )
        ),
        insert(
            rows(
                key=session_key,
                kind="begin",
                namespace="''",
                family=person,
                user=person,
                src=session_runs,
            )
        ),
        insert(
            rows(
                key=session_key,
                kind="read",
                namespace=ns.format(salt=3),
                family=person,
                user=person,
                src=session_reads,
            )
        ),
    ]


def write_days(ch: Any, org: str, days: int, scale: float = 1.0) -> int:
    """Write `days` days of the mix under `org`; the rows written."""
    before = _rows(ch, org)
    for day in range(days):
        for sql in day_statements(org, day, scale):
            ch.command(sql, settings={"async_insert": 0})
    return _rows(ch, org) - before


def _rows(ch: Any, org: str) -> int:
    return int(
        ch.query(
            "SELECT count() FROM loom.run_reads WHERE org = {org:String}", {"org": org}
        ).result_rows[0][0]
    )


def table_size(ch: Any) -> tuple[int, int]:
    """The compressed bytes and the rows of the table's active parts, every org's: the
    bytes a row takes is the one divided by the other."""
    result = ch.query(
        "SELECT sum(data_compressed_bytes), sum(rows) FROM system.parts "
        "WHERE database = 'loom' AND table = 'run_reads' AND active"
    )
    size, rows = result.result_rows[0]
    return int(size or 0), int(rows or 0)


def run(args: argparse.Namespace) -> None:
    from bench.scale_load import ch_client, harness_env

    ch = ch_client(harness_env(args.env))
    written = write_days(ch, args.org, args.days, args.scale)
    ch.command("OPTIMIZE TABLE loom.run_reads FINAL")
    size, rows = table_size(ch)
    print(f"rows a day: {written // max(1, args.days):,}")
    print(f"compressed bytes: {size:,} for {rows:,} rows ({size / max(1, rows):.1f} a row)")


def scale_org(value: str) -> str:
    """`--org`: `scale-` then lowercase letters, digits and dashes."""
    if not _ORG.fullmatch(value):
        raise argparse.ArgumentTypeError(
            f"{value!r}: an org of the harness's own, scale- then lowercase letters, digits "
            "and dashes"
        )
    return value


def add_parser(sub: Any) -> None:
    r = sub.add_parser("run-reads", help="the run record's rows a day and bytes on disk")
    r.add_argument("--days", type=int, default=1)
    r.add_argument("--scale", type=float, default=1.0, help="share of the day's mix")
    r.add_argument(
        "--org",
        type=scale_org,
        default=f"scale-run-reads-{uuid.uuid4().hex[:8]}",
        help="a new org: scale- then lowercase letters, digits and dashes (default: a fresh one)",
    )
