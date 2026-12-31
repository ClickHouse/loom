"""A deployment's shapes and the moves up them (docs/operations/deployment-moves.md).

    lite                  Loom Lite: the server on embedded chDB, one data directory
    clickhouse            a ClickHouse server: the bundled one, self-managed or ClickHouse Cloud
    clickhouse+postgres   the Postgres memory authority beside ClickHouse

A deployment moves up the ladder or sideways, never down: `loom deployment move` refuses
any other move, and `deployment.status` lists the moves open to a deployment with the
command that makes each."""

from __future__ import annotations

import urllib.parse
from dataclasses import dataclass
from typing import Literal

from server.core.lite_command import lite_move

LITE: Literal["lite"] = "lite"
CLICKHOUSE: Literal["clickhouse"] = "clickhouse"
POSTGRES: Literal["clickhouse+postgres"] = "clickhouse+postgres"
Shape = Literal["lite", "clickhouse", "clickhouse+postgres"]
RANK: dict[str, int] = {LITE: 0, CLICKHOUSE: 1, POSTGRES: 2}

_CH_URL = "https://default@<host>:8443"
_PG_DSN = "postgres://<user>@<host>:5432/<database>"


@dataclass(frozen=True)
class NextMove:
    to_shape: Shape
    what: str
    command: str


def shape_of(storage: str, authority: str) -> Shape:
    """The shape the settings `storage` and `storage_authority` give."""
    if storage == "chdb":
        return LITE
    return POSTGRES if authority == "postgres" else CLICKHOUSE


def next_moves(shape: str, lite_flags: str = "") -> list[NextMove]:
    """The moves open to a deployment of `shape`, each with its command, a dry run until
    `--apply` is added. A password goes in LOOM_MOVE_CH_PASSWORD and the DSN may go in
    LOOM_MOVE_PG_DSN instead of the command line. A Lite directory moves with the Lite
    package's command (`loom lite` with the `loom` CLI) and `lite_flags`, the `--path` of a
    directory other than the default."""
    if shape == LITE:
        move = lite_move(lite_flags, f" --to-clickhouse {_CH_URL}")
        return [
            NextMove(
                CLICKHOUSE,
                "onto a ClickHouse server: the bundled one, self-managed or ClickHouse Cloud",
                move,
            ),
            NextMove(
                POSTGRES,
                "onto a ClickHouse server with the Postgres memory authority beside it",
                f"{move} --to-postgres {_PG_DSN}",
            ),
        ]
    if shape == CLICKHOUSE:
        return [
            NextMove(
                CLICKHOUSE,
                "onto another ClickHouse server, such as ClickHouse Cloud",
                f"loom deployment move --to-clickhouse {_CH_URL}",
            ),
            NextMove(
                POSTGRES,
                "the Postgres memory authority beside this ClickHouse",
                f"loom deployment move --to-postgres {_PG_DSN}",
            ),
            NextMove(
                POSTGRES,
                "onto another ClickHouse server with the Postgres memory authority beside it",
                f"loom deployment move --to-clickhouse {_CH_URL} --to-postgres {_PG_DSN}",
            ),
        ]
    return [
        NextMove(
            POSTGRES,
            "onto another Postgres, such as a managed one, beside this ClickHouse",
            f"loom deployment move --to-postgres {_PG_DSN}",
        ),
        NextMove(
            POSTGRES,
            "onto another ClickHouse server and another Postgres",
            f"loom deployment move --to-clickhouse {_CH_URL} --to-postgres {_PG_DSN}",
        ),
    ]


@dataclass(frozen=True)
class BringIn:
    what: str
    command: str


def bring_in(shape: str) -> list[BringIn]:
    """The ways to bring another installation's orgs into a deployment of `shape`, each
    with its command, a dry run until `--apply` is added (docs/operations/consolidation.md).
    Each takes a deployment of this type and version alone (`deployment_versions`). On
    Loom Lite the page offers none: Lite takes in another Lite directory from the command
    line (`loom instance merge --from-lite`)."""
    merge = BringIn(
        "another installation's orgs, of this deployment's type and version, into orgs that "
        "exist here, or under other names; its memory history, conversations, tasks and runs "
        "stay behind",
        "loom instance merge --from https://<loom-host> --from-token-file <platform-admin-token>"
        " --org <org>",
    )
    if shape == LITE:
        return []
    absorb = f"loom instance absorb --from-clickhouse {_CH_URL}/loom"
    if shape == POSTGRES:
        # Its live memory is in its Postgres: a deployment of this shape is absorbed whole.
        absorb += " --from-postgres postgres://<user>@<host>:5432/<database>"
    what = (
        "every row of another deployment of this type and version, history included, as orgs "
        "new here: passes while it serves, then a last one once it stopped"
    )
    return [BringIn(what, f"{absorb} --source-secret-file <its-root-secret> --live"), merge]


def postgres_address(dsn: str, pgport: str) -> str:
    """`host:port/database` of a Postgres URL as asyncpg reads it, with no user or password
    (`postgres_parts`); '' where it names no host."""
    hosts, database = postgres_parts(dsn, pgport)
    return hosts + (f"/{database}" if hosts and database else "")


def postgres_parts(dsn: str, pgport: str) -> tuple[str, str]:
    """The hosts and the database of a Postgres URL as asyncpg reads them, `pgport` being
    the environment's `PGPORT`. The URL's own hosts each take their port, else the default
    (`pgport`, else 5432), and the query's `port` is not read; with no host in the URL, the
    query's `host` is read, and the query's `port`, where it names one, is every host's
    over a port the host gives. The database is the one the path names; the query's
    `dbname` or `database` only where the URL has no path. Several hosts are listed as the
    URL gives them. No hosts for a DSN in another form, one that names no host, a service,
    whose file a connection reads the rest from, or a port that is not a number (a default
    one included), and for a port list that is neither one port nor one per host; no
    database where the URL names none, which the driver then takes from the user or the
    environment."""
    try:
        parsed = urllib.parse.urlsplit(dsn)
    except ValueError:  # a bracket out of place, which asyncpg's parse refuses too
        return "", ""
    if parsed.scheme not in ("postgres", "postgresql"):
        return "", ""
    query = dict(urllib.parse.parse_qsl(parsed.query))
    if "service" in query:
        return "", ""
    hostspec = parsed.netloc.rpartition("@")[2]
    query_port = "" if hostspec else query.get("port", "")
    hosts = (hostspec or query.get("host", "")).split(",")
    if not hosts[0]:
        return "", ""
    ports = (query_port or pgport or "5432").split(",")
    # asyncpg reads each as a number before it looks at the hosts, a host's own port or not.
    if not all(p.isdigit() for p in ports):
        return "", ""
    if len(ports) == 1:
        ports *= len(hosts)
    elif len(ports) != len(hosts):
        return "", ""
    where = []
    for spec, default in zip(hosts, ports, strict=True):
        if spec.startswith("["):
            addr, _, rest = spec[1:].partition("]")
            addr, port = f"[{addr}]", rest.removeprefix(":")
        elif spec.startswith("/"):
            addr, port = spec, ""
        else:
            addr, _, port = spec.partition(":")
            addr = urllib.parse.unquote(addr)
        port = default if query_port else port or default
        if not port.isdigit():
            return "", ""
        where.append(f"{addr}:{port}")
    database = (
        urllib.parse.unquote(parsed.path[1:])
        if parsed.path
        else query.get("dbname") or query.get("database", "")
    )
    return ",".join(where), database


def postgres_requires_tls(dsn: str) -> bool:
    """Whether a Postgres URL's `sslmode` refuses a connection without TLS."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(dsn).query)
    return (query.get("sslmode") or [""])[-1] in ("require", "verify-ca", "verify-full")


def postgres_mismatch(
    held: tuple[str, int], recorded: tuple[str, int], *, whose: str
) -> str | None:
    """Why the Postgres that records `held` (deployment id, epoch) is not the one beside
    the ClickHouse that records `recorded`, as a boot refuses that pair, or None when it
    is; `whose` names the deployment ("this deployment's", "the source's"). A Postgres of
    the same deployment at an earlier epoch is one a move of the Postgres alone left
    behind: the move recorded the next epoch beside the ClickHouse and fenced nothing in
    the Postgres it left."""
    if held == recorded:
        return None
    why = (
        f"{whose} Postgres records deployment {held[0] or 'none'} epoch {held[1]}, its "
        f"ClickHouse deployment {recorded[0] or 'none'} epoch {recorded[1]}"
    )
    if held[0] == recorded[0] and held[1] < recorded[1]:
        why += (
            ": a move of the Postgres alone leaves the Postgres it moved from at the epoch before"
        )
    return f"{why}; name the Postgres {whose} servers use now"
