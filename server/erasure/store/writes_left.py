"""The memories a person wrote under their own account, by namespace: what a user erasure
leaves, since its scope is the rows filed under the user id and a person's own writes are
filed under another one, usually `-`. A deleted (tombstoned) memory counts: its row and
its versions keep the text until an erasure deletes them.

A row is the person's when its writer (`actor`), its kind prefix stripped and lower-cased,
is one of the user's spellings (`predicates.names_user`), or when it is a token the person
made, directly or below a token of theirs, revoked or expired ones included: a person
leaving revokes every token they made before their erasure runs. Under ClickHouse-only the
tokens are read inside the statement from `loom.service_accounts`, which shares the memory's
store. Under the Postgres authority they are read from it first: the creator is matched on
the column the server lowers, and a lineage is lowered in Python, each as lowerUTF8 lowers
it, whatever the database's locale. The writers of the heads and of the writes held for a
later admission are matched folded under "C". A writer longer in bytes than in characters,
which that fold may leave a capital in, is read once when its fold matches a pattern of a
kind prefix followed by a spelling, or of a token (`pg_spellings.like_pattern`), and lowered
in Python, and the count matches those that are the person's, so a writer is matched as
lowerUTF8 matches it there too. When no spelling or token has a pattern, each writer
lowering to one folds to it, and that read is skipped. Nothing is cached and no list is
cut. A revoked token whose name a later token took has no row there (`ORDER BY (org,
name)`), and its writes are not counted.
"""

from __future__ import annotations

from typing import Any

from server.core import pg
from server.core.pg_registry import folded, folded_or_wide
from server.core.principals import USER
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.exports import Shown
from server.erasure.store.pg_spellings import HEAD_WRITER, like_pattern, lowers_to
from server.erasure.store.predicates import names_user, pg_names_user
from server.memory.domain.trust import HUMAN_PREFIX, PROCESS_PREFIX, principal_subject

# The `process:` actor of every token in the org made by one of the spellings, directly or
# below a token of theirs (`service_accounts._MADE_BY`, lower-cased).
_TOKENS_MADE = (
    "SELECT lowerUTF8(concat('process:', sa_subject)) AS actor FROM loom.service_accounts FINAL"
    " WHERE org = {org:String} AND (lowerUTF8(created_by) IN {spellings:Array(String)}"
    " OR arrayExists(s -> has({spellings:Array(String)}, lowerUTF8(s)), lineage))"
)
# Under the Postgres authority, the tokens a spelling (`$2`) made, on the creator the server
# lowered, or may have made below a token of theirs, whose lineage `_made_by` lowers.
_PG_TOKENS_MADE = (
    "SELECT sa_subject, created_by_folded, lineage FROM loom.service_accounts"
    " WHERE org = $1 AND (created_by_folded = ANY($2::text[])"
    " OR EXISTS (SELECT 1 FROM unnest(lineage) AS s"
    f" WHERE {folded_or_wide('s', 'ANY($2::text[])')}))"
)

# The namespaces one answer lists; one more is read to say the list is cut.
NAMESPACES_MAX = 100  # not a setting: the wire contract


async def memories_written_left(
    org: str,
    user_id: str,
    spellings: list[str],
    *,
    shown: Shown,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, int]], bool]:
    """(namespace, memories) for each namespace `shown` shows that holds a memory the user
    (`spellings`, lower-cased) or a token they made wrote and filed under another user id,
    deleted ones included, by name, at most `NAMESPACES_MAX`; and whether more namespaces
    hold one. Under the Postgres authority its heads and token rows are read, so a write
    ClickHouse has not received is counted, and so is a write Postgres holds for a later
    admission, which commits under the writer's account once admitted."""
    if pg.enabled():
        rows = await _pg_counts(org, user_id, spellings, shown)
    else:
        ch = ch or _default_client()
        shown_sql, shown_params = shown.clause()
        rows = await ch.query_all(
            f"""
            SELECT namespace, count() AS n
            FROM loom.memory FINAL
            WHERE org = {{org:String}} AND user_id != {{uid:String}}
              AND ({names_user("actor")} OR lowerUTF8(actor) IN ({_TOKENS_MADE}))
              {shown_sql}
            GROUP BY namespace
            ORDER BY namespace
            LIMIT {{lim:UInt64}}
            """,
            params={
                "org": org,
                "uid": user_id,
                "spellings": spellings,
                "lim": NAMESPACES_MAX + 1,
                **shown_params,
            },
        )
    counts = [(str(r["namespace"]), int(r["n"])) for r in rows]
    return counts[:NAMESPACES_MAX], len(counts) > NAMESPACES_MAX


# The rows that hold a memory a writer wrote, each as its table and filter, and its writer:
# the heads, and the writes held for a later admission, which commit under the writer's
# account once admitted.
_WRITES = (
    ("loom.memory_current WHERE org = $1 AND user_id <> $2", HEAD_WRITER),
    ("loom.memory_held_writes WHERE org = $1 AND user_id <> $2 AND verdict = 'held'", "actor"),
)
# What a writer may hold before the subject a spelling names: nothing, or a kind that
# `trust.PRINCIPAL_KINDS` strips. The patterns spell the kinds out: stripping them with that
# expression from every wide head takes several times as long.
_KIND_PREFIXES = ("", HUMAN_PREFIX, f"{HUMAN_PREFIX}{USER}", PROCESS_PREFIX)


def _wide(writer: str) -> str:
    """Whether `writer` is longer in bytes than in characters: `folded` may leave a capital
    in it, so Python lowers it."""
    return f"octet_length({writer}) > length({writer})"


async def _pg_counts(
    org: str, user_id: str, spellings: list[str], shown: Shown
) -> list[dict[str, Any]]:
    if pg.unstorable((org, user_id)):
        return []
    storable = [w for w in spellings if not pg.unstorable(w)]
    tokens = await tokens_made(org, storable)
    # Each wide writer whose fold matches a pattern of a spelling or a token, once: Python
    # keeps those that lower to one, which the count then matches as stored. A name with no
    # pattern needs no such read: every writer lowering to it folds to it, which the count
    # matches.
    spelled = [p for p in map(like_pattern, storable) if p is not None]
    patterns = [kind + p for p in spelled for kind in _KIND_PREFIXES]
    patterns += [p for p in map(like_pattern, tokens) if p is not None]
    mine: list[str] = []
    if patterns:
        wide = await pg.fetch(
            " UNION ".join(
                f"SELECT {writer} AS writer FROM {source} AND {_wide(writer)} "
                f"AND {folded(writer)} LIKE ANY($3::text[])"
                for source, writer in _WRITES
            ),
            org,
            user_id,
            patterns,
        )
        wanted, made = set(storable), set(tokens)
        mine = [r["writer"] for r in wide if _wrote(r["writer"], wanted, made)]
    shown_sql, shown_args = shown.pg_clause(7)
    # A key held beside its head, or held more than once, is one memory.
    keys = " UNION ".join(
        f"SELECT namespace, agent, user_id, session_id, memory_key FROM {source} "
        f"AND ({pg_names_user(writer, '$3')} OR {folded(writer)} = ANY($4::text[]) "
        f"OR {writer} = ANY($5::text[])){shown_sql}"
        for source, writer in _WRITES
    )
    rows = await pg.fetch(
        f"SELECT namespace, count(*) AS n FROM ({keys}) AS k "
        "GROUP BY namespace ORDER BY namespace LIMIT $6",
        org,
        user_id,
        storable,
        tokens,
        mine,
        NAMESPACES_MAX + 1,
        *shown_args,
    )
    return [dict(r) for r in rows]


def _wrote(actor: str, spellings: set[str], tokens: set[str]) -> bool:
    """Whether the writer `actor` is one of `spellings` or `tokens`, lowered as lowerUTF8
    lowers it."""
    return lowers_to(principal_subject(actor), spellings) or lowers_to(actor, tokens)


async def tokens_made(
    org: str, spellings: list[str], *, ch: _CHClient | None = None, conn: Any = None
) -> list[str]:
    """The `process:` actors, lower-cased, of the tokens of `org` that one of `spellings`
    (lower-cased) made, directly or below a token of theirs, revoked or expired ones too,
    as `memories_written_left` matches them: under the Postgres authority read on `conn`,
    or on a connection of the pool, by the spellings it can store."""
    if pg.enabled():
        held = [w for w in spellings if not pg.unstorable(w)]
        return [f"{PROCESS_PREFIX}{s}".lower() for s in await _pg_tokens_made(org, held, conn)]
    rows = await (ch or _default_client()).query_all(
        _TOKENS_MADE, params={"org": org, "spellings": spellings}
    )
    return [str(r["actor"]) for r in rows]


async def _pg_tokens_made(org: str, spellings: list[str], conn: Any = None) -> list[str]:
    """The subjects of the tokens of `org` that one of `spellings` (lower-cased) made,
    directly or below a token of theirs, revoked or expired ones too, read on `conn` or on
    a connection of the pool."""
    if not spellings:
        return []
    rows = await (pg if conn is None else conn).fetch(_PG_TOKENS_MADE, org, spellings)
    wanted = set(spellings)
    return [str(r["sa_subject"]) for r in rows if _made_by(r, wanted)]


def _made_by(row: Any, wanted: set[str]) -> bool:
    """Whether one of `wanted` made the token `row`, directly or below a token of theirs."""
    if row["created_by_folded"] in wanted:
        return True
    return any(lowers_to(s, wanted) for s in row["lineage"])
