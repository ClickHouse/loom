"""The statements behind the names a replaced decision left in other memories
(`server.memory.app.names_replaced`).

`replaced_rows` lists a namespace's decisions whose text, supersession or set-aside changed,
newest change first. It reads narrow columns of every version of the namespace, so it runs
only behind a read, at most once a minute a process and namespace. `rows_naming` reads the
live memories whose excerpt may use one name: their keys through the text index on the
lowercase excerpt, then the newest version at each key; the caller decides each row."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Final, NamedTuple

from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.decision_schema import CONSTRAINT_TAG
from server.memory.domain.fact_scope import SCOPE_TAGS
from server.memory.domain.memory_stage import RULE_TYPES
from server.memory.domain.record_kinds import SET_ASIDE
from server.memory.domain.replaced_names import SAME, Name
from server.memory.store.lexical_pool import POOL_SETTINGS
from server.memory.store.past_time import KeyId
from server.memory.store.rows import key_in_namespace


class ReplacedRow(NamedTuple):
    """A decision with a replaced text or state: its identity, key and id, and what says
    whether its history moved since it was last read: its newest version, how many of its
    versions are redacted and how many there are, which an erasure lowers."""

    key: KeyId
    memory_id: str
    head: int
    redacted: int
    versions: int


# `replaced` is the newest version whose text, supersession or set-aside differs from the
# version before it, so a pin or a verification moves no decision ahead. A version stored
# twice changes nothing, so no FINAL.
_REPLACED_SQL = """
        SELECT agent, user_id, session_id, memory_key, toString(memory_id) AS id,
               max(version) AS head, countIf(redacted_at IS NOT NULL) AS redacted,
               uniqExact(version) AS versions,
               arrayMax(arrayMap(
                   (a, b) -> if((a.2, a.3, a.4) != (b.2, b.3, b.4), b.1, 0),
                   arrayPopBack(arraySort(groupArray((
                       version, content_sha256, status = 'superseded',
                       arrayExists(t -> startsWith(t, {aside:String}), tags)))) AS v),
                   arrayPopFront(v))) AS replaced
        FROM loom.memory_versions
        PREWHERE org = {org:String} AND namespace = {ns:String}
          AND (memory_type IN {types:Array(String)} OR has(tags, {constraint:String}))
        WHERE sensitivity != 'high' AND NOT hasAny(tags, {scoped:Array(String)})
        GROUP BY agent, user_id, session_id, memory_key, memory_id
        HAVING replaced > 0
           AND argMax(tombstoned_at IS NULL
                      AND status IN ('active', 'conflicted', 'superseded'), version)
        ORDER BY replaced DESC, memory_key, agent, user_id, session_id, id
        LIMIT {limit:UInt32}
        """


async def replaced_rows(
    org: str, namespace: str, *, limit: int, ch: _CHClient | None = None
) -> list[ReplacedRow]:
    """The decisions, preferences and constraints of the whole namespace, whatever one user
    may read, with a replaced text or state and a head that is live or superseded: newest
    replacement first, at most `limit`."""
    rows = await (ch or _default_client()).query_all(
        _REPLACED_SQL,
        {
            "org": org,
            "ns": namespace,
            "types": list(RULE_TYPES),
            "constraint": CONSTRAINT_TAG,
            "scoped": list(SCOPE_TAGS),
            "aside": SET_ASIDE,
            "limit": limit,
        },
    )
    return [
        ReplacedRow(
            (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"])),
            str(r["id"]),
            int(r["head"]),
            int(r["redacted"]),
            int(r["versions"]),
        )
        for r in rows
    ]


class NamingRow(NamedTuple):
    """A live memory whose excerpt may use a name."""

    key: KeyId
    memory_type: str
    tags: tuple[str, ...]
    version: int
    excerpt: str


# not a setting: the memories read of one name, enough to say it is too general
NAMING_ROWS: Final = 65
_KEY: Final = "agent, user_id, session_id, memory_key"
_ANY_TOKEN = "hasAnyTokens(content_excerpt_lc, {tokens:Array(String)})"
_ALL_TOKENS_AND_TEXT = (
    "hasAllTokens(content_excerpt_lc, {tokens:Array(String)})"
    " AND match(content_excerpt_lc, {pattern:String})"
)


def _live_rows_sql(columns: str, narrow: str, end: str, *, final: str = "") -> str:
    """`columns` of the live rows of the namespace that `narrow` keeps. What they say of a
    name is kept once for every reader of the namespace, so a row that carries a removal
    entry, which some reader may not read, counts for none."""
    return f"""
        SELECT {columns}
        FROM loom.memory_embeddings{final}
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND scope = 'private'
          AND tombstoned_at IS NULL AND status IN ('active', 'conflicted')
          AND (expires_at IS NULL OR expires_at > now()) AND empty(reach_removed)
          AND {narrow}
        {end}
        """


# The keys that hold a name, in any version: no FINAL, so that the read of a word many
# memories hold ends at its LIMIT. DISTINCT: a key has a row a version and embedding model,
# and a few memories edited often are no general name.
_NAMING_WORD_SQL = _live_rows_sql(f"DISTINCT {_KEY}", _ANY_TOKEN, "LIMIT {rows:UInt32}")
_NAMING_TEXT_SQL = _live_rows_sql(f"DISTINCT {_KEY}", _ALL_TOKENS_AND_TEXT, "LIMIT {rows:UInt32}")
_ROWS_AT_SQL = _live_rows_sql(
    f"{_KEY}, memory_type, tags, version, content_excerpt",
    f"({_KEY}) IN {{keys:Array(Tuple(String, String, String, String))}}",
    f"ORDER BY version DESC LIMIT 1 BY {_KEY} SETTINGS {POOL_SETTINGS}",
    final=" FINAL",
)


def _spellings(key: str) -> list[str]:
    """The tokens a text may use the word `key` by: it, its other spellings, and each with a
    plural s."""
    words = [key, *(other for other, tool in SAME.items() if tool == key)]
    return [*words, *(f"{word}s" for word in words)]


def _pattern(name: Name) -> str:
    """The lowercase text of a name that is no plain word, for ClickHouse's `match`."""
    if name.kind == "word":
        return "`" + re.escape(name.key)
    if name.kind == "path":
        return re.escape("/".join(name.key.split("/")[-2:]))
    gap = {"command": r"\s+", "phrase": r"[\s_-]+"}.get(name.kind, "")
    return gap.join(map(re.escape, name.key.split()))


def _is_plain(name: Name) -> bool:
    return name.kind == "word" and name.needs != "tick"


def naming_sql(names: Sequence[Name], params: dict[str, Any]) -> str:
    """The test that an excerpt may use one of `names`, over the bare column, binding what
    it compares in `params`. The caller decides each row (`replaced_names.mentions`)."""
    tests = []
    for i, name in enumerate(names):
        tokens = f"{{name{i}_tokens:Array(String)}}"
        if _is_plain(name):
            params[f"name{i}_tokens"] = _spellings(name.key)
            tests.append(f"hasAnyTokens(content_excerpt_lc, {tokens})")
            continue
        params |= {f"name{i}_tokens": name.parts, f"name{i}_pattern": _pattern(name)}
        tests.append(
            f"(hasAllTokens(content_excerpt_lc, {tokens})"
            f" AND match(content_excerpt_lc, {{name{i}_pattern:String}}))"
        )
    return f"({' OR '.join(tests)})"


async def rows_naming(
    org: str, namespace: str, name: Name, *, ch: _CHClient | None = None
) -> tuple[list[NamingRow], bool]:
    """The live memories of the namespace that may use `name`, one a key, and whether they
    are too many to tell: `NAMING_ROWS` of them hold a plain word, and then none is read."""
    ch = ch or _default_client()
    word = _is_plain(name)
    scope = {"org": org, "ns": namespace}
    match: dict[str, Any] = (
        {"tokens": _spellings(name.key)}
        if word
        else {"tokens": name.parts, "pattern": _pattern(name)}
    )
    holding = await ch.query_all(
        _NAMING_WORD_SQL if word else _NAMING_TEXT_SQL, scope | match | {"rows": NAMING_ROWS}
    )
    if word and len(holding) == NAMING_ROWS:
        return [], True
    if not holding:
        return [], False
    keys = sorted(map(key_in_namespace, holding))
    rows = await ch.query_all(_ROWS_AT_SQL, scope | {"keys": keys})
    return [
        NamingRow(
            key_in_namespace(r),
            str(r["memory_type"]),
            tuple(map(str, r["tags"])),
            int(r["version"]),
            str(r["content_excerpt"]),
        )
        for r in rows
    ], False
