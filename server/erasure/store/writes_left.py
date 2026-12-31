"""The memories a person wrote under their own account, by namespace: what a user erasure
leaves, since its scope is the rows filed under the user id and a person's own writes are
filed under another one, usually `-`. A deleted (tombstoned) memory counts: its row and
its versions keep the text until an erasure deletes them.

A row is the person's when its writer (`actor`), its kind prefix stripped and lower-cased,
is one of the user's spellings (`trust.names_user`), or when it is a token the person
made, directly or below a token of theirs, revoked or expired ones included: a person
leaving revokes every token they made before their erasure runs. Under ClickHouse-only the
tokens are read inside the statement from `loom.service_accounts`, which shares the memory's
store. Under the Postgres authority they are read from it first: the creator is matched on
the column the server lowers, and a lineage is lowered in Python, each as lowerUTF8 lowers
it, whatever the database's locale. The heads' writers are matched folded under "C". A
writer longer in bytes than in characters, which that fold may leave a capital in, is read
once when its fold matches a pattern of a kind prefix followed by a spelling, or of a token
(`pg_spellings.like_pattern`), and lowered in Python, and the count matches those that are
the person's, so a writer is matched as lowerUTF8 matches it there too. When no spelling or
token has a pattern, each writer lowering to one folds to it, and that read is skipped.
Nothing is cached and no list is cut. A revoked token whose name a later token took has no
row there (`ORDER BY (org, name)`), and its writes are not counted.
"""

from __future__ import annotations

from typing import Any

from server.core import label_scope, pg
from server.core.naming import MEMORY_FINAL_SKIPS_RESERVED
from server.core.pg_registry import folded, folded_or_wide
from server.core.principals import HUMAN_PREFIX, PROCESS_PREFIX, USER
from server.core.repo_base import _CHClient, _default_client
from server.erasure.store.exports import Shown
from server.erasure.store.pg_spellings import HEAD_WRITER, like_pattern, lowers_to
from server.erasure.store.predicates import pg_names_user
from server.memory.domain.trust import names_user, principal_subject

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
    label: label_scope.LabelScope | None = None,
    ch: _CHClient | None = None,
) -> tuple[list[tuple[str, int]], bool]:
    """(namespace, memories) for each namespace `shown` shows that holds a memory the user
    (`spellings`, lower-cased) or a token they made wrote and filed under another user id,
    deleted ones included, by name, at most `NAMESPACES_MAX`; and whether more namespaces
    hold one. Under `label`, the caller's org-wide label scope, a row a lapsed removal
    hides from the caller is not counted (None: every row, for a caller from whom no row
    is hidden). Under the Postgres authority its heads and token rows are read, so a write
    ClickHouse has not received is counted."""
    if pg.enabled():
        rows = await _pg_counts(org, user_id, spellings, shown, label)
    else:
        ch = ch or _default_client()
        shown_sql, shown_params = shown.clause()
        if label is not None:
            shown_sql += " AND " + label_scope.namespaces_sql(
                label, shown_params, prefix="wl", table="loom.memory"
            )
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
            settings=MEMORY_FINAL_SKIPS_RESERVED,
        )
    counts = [(str(r["namespace"]), int(r["n"])) for r in rows]
    return counts[:NAMESPACES_MAX], len(counts) > NAMESPACES_MAX


# Whether a head's writer is longer in bytes than in characters: `folded` may leave a
# capital in it, so Python lowers it.
_WIDE = f"octet_length({HEAD_WRITER}) > length({HEAD_WRITER})"
# What a writer may hold before the subject a spelling names: nothing, or a kind that
# `trust.PRINCIPAL_KINDS` strips. The patterns spell the kinds out: stripping them with that
# expression from every wide head takes several times as long.
_KIND_PREFIXES = ("", HUMAN_PREFIX, f"{HUMAN_PREFIX}{USER}", PROCESS_PREFIX)


async def _pg_counts(
    org: str,
    user_id: str,
    spellings: list[str],
    shown: Shown,
    label: label_scope.LabelScope | None,
) -> list[dict[str, Any]]:
    if pg.unstorable((org, user_id)):
        return []
    held = [w for w in spellings if not pg.unstorable(w)]
    tokens = await tokens_made(org, held)
    # Each wide writer whose fold matches a pattern of a spelling or a token, once: Python
    # keeps those that lower to one, which the count then matches as stored. A name with no
    # pattern needs no such read: every writer lowering to it folds to it, which the count
    # matches.
    spelled = [p for p in map(like_pattern, held) if p is not None]
    patterns = [kind + p for p in spelled for kind in _KIND_PREFIXES]
    patterns += [p for p in map(like_pattern, tokens) if p is not None]
    mine: list[str] = []
    if patterns:
        wide = await pg.fetch(
            f"SELECT DISTINCT {HEAD_WRITER} AS writer FROM loom.memory_current "
            f"WHERE org = $1 AND user_id <> $2 AND {_WIDE} "
            f"AND {folded(HEAD_WRITER)} LIKE ANY($3::text[])",
            org,
            user_id,
            patterns,
        )
        wanted, made = set(held), set(tokens)
        mine = [r["writer"] for r in wide if _wrote(r["writer"], wanted, made)]
    args: list[Any] = [org, user_id, held, tokens, mine, NAMESPACES_MAX + 1]
    shown_sql, shown_args = shown.pg_clause(len(args) + 1)
    args += shown_args
    if label is not None:
        shown_sql += " AND " + label_scope.pg_namespaces(
            label, label_scope.binder(args), table="loom.memory"
        )
    rows = await pg.fetch(
        "SELECT namespace, count(*) AS n FROM loom.memory_current "
        "WHERE org = $1 AND user_id <> $2 "
        f"AND ({pg_names_user(HEAD_WRITER, '$3')} OR {folded(HEAD_WRITER)} = ANY($4::text[]) "
        f"OR {HEAD_WRITER} = ANY($5::text[])){shown_sql} "
        "GROUP BY namespace ORDER BY namespace LIMIT $6",
        *args,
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
