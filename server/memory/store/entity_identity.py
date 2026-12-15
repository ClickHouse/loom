"""Statements on the entity identity tables: the alias map, read by name and by canonical
(its `by_canonical` projection), and `loom.entity_decisions`, the identity decisions
people make about stored names (docs/architecture/storage-layout.md). Every read that
matches entity names reaches them through `server.memory.app.identity`.

A decision is stored as one row per name it names, sorted by `(org, namespace, name,
decision_id)`, so the decisions naming a set of names are a primary-key read. A revoke
inserts a new version of every row of the decision. Map and decision rows are inserted
committed: the map is partitioned by org, so a shared flush spanning many orgs would fail
every insert waiting on it, and a decision is read on another replica right after it is
answered.

`loom.entity_name_keys` files each name the resolver maps under its blocking keys
(`server.memory.domain.entity_blocking`), sorted by `(org, namespace, kind, key, clen,
name)`, so the stored names a new name may join are primary-key reads. Its rows are
inserted asynchronously and waited for: the table is not partitioned by org."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core.ch_writes import async_insert_settings, committed_insert_settings
from server.core.datetimes import naive_utc_now
from server.core.repo_base import _CHClient
from server.memory.domain.entity_blocking import WINDOW_KINDS, name_keys
from server.memory.domain.entity_identity import PERSON_KINDS, Decision, MapRow
from server.memory.domain.trust import fold_principal
from server.memory.store.graph_support import read_once_sql

DECISIONS = "loom.entity_decisions"
MAP = "loom.entity_canonical_map"
KEYS = "loom.entity_name_keys"
# not a setting: confirmed members one head answers; one more than a read uses marks it capped
MEMBERS_CAP: Final = 257
# not a setting: candidate rows one head reads from the projection before confirming them
INNER_CAP: Final = 1024
# not a setting: names one blocking key answers a new name; a key holding more is cut
PER_KEY: Final = 500
# not a setting: longer file names one prefix range answers a new name
RANGE_CAP: Final = 200


@dataclass(frozen=True, slots=True)
class DecisionRow:
    """One decision as a read gives it. `revoked_at`, `version` and the detail columns
    are filled by the reads that select them."""

    decision_id: str
    kind: str
    entity: str
    other: str
    keep: str
    actor: str
    decided_at: datetime
    revoked_at: datetime | None = None
    version: int = 0
    gate_reason: str = ""
    reason: str = ""
    revoked_by: str = ""
    revoke_reason: str = ""

    def decision(self) -> Decision:
        """The decision as reads apply it."""
        return Decision(
            self.decision_id,
            self.kind,
            self.entity,
            self.other,
            self.keep,
            self.actor,
            self.decided_at,
        )


def decision_rows(
    *,
    org: str,
    namespace: str,
    decision_id: str,
    kind: str,
    entity: str,
    other: str = "",
    keep: str = "",
    reason: str = "",
    gate_reason: str = "",
    agent: str = "-",
    actor: str,
    source_class: str,
    decided_at: datetime,
    version: int,
    revoked_at: datetime | None = None,
    revoked_by: str = "",
    revoke_reason: str = "",
) -> list[dict[str, Any]]:
    """The rows of one decision, one per name it names: `entity` and `other` (one row
    when `other` is empty or the same name), and the name '' for a `pass_summary`. A
    revoke builds them again with `revoked_at` set and a later `version`. `actor` and
    `revoked_by` are stored case-folded, the form a user erasure matches
    (`server.erasure.store.predicates.label_actors`). They are the only people a decision
    names: `user_id` and `session_id` are '-' on every row, so neither a user nor a
    session erasure has a decision row to find by them."""
    names = (
        ("",) if kind == "pass_summary" else tuple(dict.fromkeys(n for n in (entity, other) if n))
    )
    row = {
        "org": org,
        "namespace": namespace,
        "decision_id": decision_id,
        "kind": kind,
        "entity": entity,
        "other": other,
        "keep": keep,
        "reason": reason,
        "gate_reason": gate_reason,
        "agent": agent,
        "user_id": "-",
        "session_id": "-",
        "actor": fold_principal(actor),
        "source_class": source_class,
        "decided_at": decided_at,
        "revoked_at": revoked_at,
        "revoked_by": fold_principal(revoked_by),
        "revoke_reason": revoke_reason,
        "version": version,
    }
    return [{**row, "name": name} for name in names]


_COLUMNS = (
    "toString(decision_id) AS decision_id, toString(kind) AS kind, entity, other, keep, "
    "actor, decided_at"
)
_DETAIL = ", gate_reason, reason, revoked_by, revoke_reason"


async def decisions_naming(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    names: Sequence[str],
    include_revoked: bool = False,
    kinds: Sequence[str] = PERSON_KINDS,
    detail: bool = False,
) -> list[DecisionRow]:
    """The decisions of `kinds` that name any of `names`, in force unless
    `include_revoked`: one granule per name at most. A decision naming two of them comes
    once per name; callers deduplicate by id. `detail` adds the gate reason and the
    words, which only a listing of decisions shows."""
    if not names:
        return []
    rows = await ch.query_all(
        f"""
        SELECT {_COLUMNS}, revoked_at, version{_DETAIL if detail else ""}
        FROM {DECISIONS} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND name IN {{names:Array(String)}} AND kind IN {{kinds:Array(String)}}
          AND (revoked_at IS NULL OR {{include_revoked:UInt8}})
        """,
        params={
            "org": org,
            "ns": namespace,
            "names": list(names),
            "kinds": list(kinds),
            "include_revoked": int(include_revoked),
        },
    )
    return [DecisionRow(**r) for r in rows]


async def hidden_names(
    ch: _CHClient, *, org: str, namespace: str, names: Sequence[str]
) -> set[str]:
    """Those of `names` a `not_entity` in force hides: the far side of a read, the names
    its gather did not reach. One granule per name at most."""
    if not names:
        return set()
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT name FROM {DECISIONS} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND name IN {{names:Array(String)}} AND kind = 'not_entity' AND revoked_at IS NULL
        """,
        params={"org": org, "ns": namespace, "names": list(names)},
    )
    return {str(r["name"]) for r in rows}


async def namespace_decisions(ch: _CHClient, *, org: str, namespace: str) -> list[DecisionRow]:
    """Every person decision in force in the namespace, once each: the namespace's
    decision rows, at most 2 x 10^4 at 10^4 decisions."""
    rows = await ch.query_all(
        f"""
        SELECT {_COLUMNS}
        FROM {DECISIONS} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND kind IN {{kinds:Array(String)}} AND revoked_at IS NULL
        LIMIT 1 BY decision_id
        """,
        params={"org": org, "ns": namespace, "kinds": list(PERSON_KINDS)},
    )
    return [DecisionRow(**r) for r in rows]


async def pass_summary(ch: _CHClient, *, org: str, namespace: str) -> DecisionRow | None:
    """The namespace's `pass_summary` row (name ''), whose `reason` holds the one-time
    pass's counts as JSON; None when the pass has not written one."""
    row = await ch.query_one(
        f"""
        SELECT {_COLUMNS}, revoked_at, version{_DETAIL}
        FROM {DECISIONS} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND name = '' AND kind = 'pass_summary'
        LIMIT 1
        """,
        params={"org": org, "ns": namespace},
    )
    return DecisionRow(**row) if row else None


_MAP_COLUMNS = "mention_text, canonical_text, strategy, confidence, created_at"


def _map_rows(rows: list[dict[str, Any]]) -> dict[str, MapRow]:
    return {
        str(r["mention_text"]): MapRow(
            mention=str(r["mention_text"]),
            canonical=str(r["canonical_text"]),
            strategy=str(r["strategy"]),
            confidence=float(r["confidence"]),
            created_at=r["created_at"],
        )
        for r in rows
    }


async def map_rows(
    ch: _CHClient, *, org: str, namespace: str, names: Sequence[str]
) -> dict[str, MapRow]:
    """Each of `names`' own newest map row; a name with none is absent. A primary-key
    point read per name."""
    if not names:
        return {}
    rows = await ch.query_all(
        f"""
        SELECT {_MAP_COLUMNS}
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND mention_text IN {{names:Array(String)}} AND tombstoned_at IS NULL
        """,
        params={"org": org, "ns": namespace, "names": list(names)},
    )
    return _map_rows(rows)


async def map_page(
    ch: _CHClient, *, org: str, namespace: str, after: str, limit: int
) -> list[MapRow]:
    """The namespace's next `limit` newest map rows past the mention `after`, in mention
    order: the one-time pass's page."""
    rows = await ch.query_all(
        f"""
        SELECT {_MAP_COLUMNS}
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND mention_text > {{after:String}} AND tombstoned_at IS NULL
        ORDER BY mention_text
        LIMIT {{limit:UInt32}}
        """,
        params={"org": org, "ns": namespace, "after": after, "limit": limit},
    )
    return list(_map_rows(rows).values())


async def next_namespace(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    refused: Collection[str],
    within_org: bool = False,
) -> tuple[str, str] | None:
    """The first (org, namespace) after (`org`, `namespace`) that holds a map row, leaving
    out the orgs `refused` lists; with `within_org`, the next namespace of `org` alone.
    None past the last."""
    where = (
        "org = {org:String} AND namespace > {ns:String}"
        if within_org
        else "(org > {org:String} OR (org = {org:String} AND namespace > {ns:String}))"
    )
    row = await ch.query_one(
        f"""
        SELECT org, namespace FROM {MAP}
        WHERE {where} AND org NOT IN {{refused:Array(String)}}
        ORDER BY org, namespace
        LIMIT 1
        """,
        params={"org": org, "ns": namespace, "refused": sorted(refused)},
    )
    return (str(row["org"]), str(row["namespace"])) if row else None


async def namespace_count(ch: _CHClient) -> int:
    """How many namespaces hold a map row, in every org."""
    row = await ch.query_one(f"SELECT uniqExact(org, namespace) AS n FROM {MAP}")
    return int((row or {}).get("n") or 0)


def map_row(
    org: str,
    namespace: str,
    mention: str,
    canonical: str,
    *,
    strategy: str,
    confidence: float = 1.0,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    """One `loom.entity_canonical_map` row: `mention` points at `canonical` (itself for a
    self row). `created_at` keeps when the mention was first mapped; now for none."""
    now = naive_utc_now()
    return {
        "org": org,
        "namespace": namespace,
        "mention_text": mention,
        "canonical_text": canonical,
        "confidence": confidence,
        "strategy": strategy,
        "evidence_count": 1,
        "created_at": created_at or now,
        "updated_at": now,
        "tombstoned_at": None,
    }


async def namespace_joins(ch: _CHClient, *, org: str, namespace: str) -> dict[str, MapRow]:
    """Every join of the namespace: each name whose own newest map row points at another
    name. Reads the namespace's whole map range and returns its joins, a small share of
    its rows (a name's self row is no join)."""
    rows = await ch.query_all(
        f"""
        SELECT {_MAP_COLUMNS}
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND mention_text != canonical_text AND tombstoned_at IS NULL
        """,
        params={"org": org, "ns": namespace},
    )
    return _map_rows(rows)


async def taxonomy_versions(ch: _CHClient, *, org: str, namespace: str) -> tuple[int, int, int]:
    """The namespace's newest memory, map and decision versions, 0 for a table that holds
    none of its rows: the key of `namespace.taxonomy`'s memo. A decision, a revoke and a
    join each insert a newer version, so each moves the key as a memory write does."""
    row = await ch.query_one(
        f"""
        SELECT
          (SELECT max(version) FROM loom.memory
           WHERE org = {{org:String}} AND namespace = {{ns:String}}) AS v,
          (SELECT max(version) FROM {MAP}
           WHERE org = {{org:String}} AND namespace = {{ns:String}}) AS mv,
          (SELECT max(version) FROM {DECISIONS}
           WHERE org = {{org:String}} AND namespace = {{ns:String}}) AS dv
        """,
        params={"org": org, "ns": namespace},
    )
    row = row or {}
    return int(row.get("v") or 0), int(row.get("mv") or 0), int(row.get("dv") or 0)


async def degree(
    ch: _CHClient, *, org: str, namespace: str, names: Sequence[str]
) -> dict[str, int]:
    """Each of `names`' summed co-occurrence degree (`loom.entity_degree`); a name with
    no edge is absent."""
    if not names:
        return {}
    rows = await ch.query_all(
        """
        SELECT entity, sum(degree) AS n FROM loom.entity_degree
        WHERE org = {org:String} AND namespace = {ns:String}
          AND entity IN {names:Array(String)}
        GROUP BY entity
        """,
        params={"org": org, "ns": namespace, "names": list(names)},
    )
    return {str(r["entity"]): int(r["n"]) for r in rows}


# The members of each head from `by_canonical`, read once: no FINAL, so a mention appears
# once per stored version that points at the head, deduplicated before the per-head cap.
_MEMBER_ROWS = read_once_sql(
    (
        "member_rows",
        f"""
        SELECT canonical_text, mention_text
        FROM {MAP}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND canonical_text IN {{heads:Array(String)}} AND mention_text != canonical_text
        GROUP BY canonical_text, mention_text
        ORDER BY canonical_text, mention_text
        LIMIT {INNER_CAP} BY canonical_text""",
        ("canonical_text", "mention_text"),
    )
)
# Each member confirmed by its own newest map row, then each head's inner row count, so a
# head whose inner read hit INNER_CAP is capped even when fewer than MEMBERS_CAP confirm.
_MEMBERS_OF = f"""{_MEMBER_ROWS}
    SELECT canonical_text, mention_text, toUInt64(0) AS inner_rows FROM (
        SELECT canonical_text, mention_text
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND mention_text IN (SELECT mention_text FROM member_rows)
          AND canonical_text IN {{heads:Array(String)}} AND mention_text != canonical_text
          AND tombstoned_at IS NULL
        ORDER BY canonical_text, mention_text
        LIMIT {MEMBERS_CAP} BY canonical_text)
    UNION ALL
    SELECT canonical_text, '' AS mention_text, count() AS inner_rows
    FROM member_rows GROUP BY canonical_text"""


async def members_of(
    ch: _CHClient, *, org: str, namespace: str, heads: Sequence[str]
) -> tuple[dict[str, list[str]], set[str]]:
    """Each head's members, the mentions whose newest map row points at it, and the
    heads that are capped: `MEMBERS_CAP` confirmed members, or `INNER_CAP` rows read
    for them. One statement for every head; a head with no member is absent."""
    if not heads:
        return {}, set()
    rows = await ch.query_all(
        _MEMBERS_OF, params={"org": org, "ns": namespace, "heads": list(heads)}
    )
    members: dict[str, list[str]] = {}
    capped: set[str] = set()
    for r in rows:
        head = str(r["canonical_text"])
        if int(r["inner_rows"]) >= INNER_CAP:
            capped.add(head)
        elif r["mention_text"]:
            members.setdefault(head, []).append(str(r["mention_text"]))
    capped |= {head for head, names in members.items() if len(names) >= MEMBERS_CAP}
    for names in members.values():
        names.sort()
    return members, capped


async def members_page(
    ch: _CHClient, *, org: str, namespace: str, head: str, after: str, limit: int
) -> tuple[list[str], str]:
    """One page of `head`'s members past `after`, in name order, with no cap on the
    pages: the members, and where the next page starts ('' after the last). A page
    reads `limit` mentions from `by_canonical` and keeps those whose newest map row
    still points at the head, so a page can hold fewer than `limit` members and still
    not be the last."""
    rows = await ch.query_all(
        f"""
        SELECT mention_text, canonical_text = {{head:String}} AND tombstoned_at IS NULL AS held
        FROM {MAP} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND mention_text IN (
              SELECT mention_text FROM {MAP}
              WHERE org = {{org:String}} AND namespace = {{ns:String}}
                AND canonical_text = {{head:String}} AND mention_text != canonical_text
                AND mention_text > {{after:String}}
              GROUP BY mention_text ORDER BY mention_text LIMIT {{limit:UInt32}})
        ORDER BY mention_text
        """,
        params={"org": org, "ns": namespace, "head": head, "after": after, "limit": limit},
    )
    members = [str(r["mention_text"]) for r in rows if r["held"]]
    return members, str(rows[-1]["mention_text"]) if rows and len(rows) >= limit else ""


def key_rows(org: str, namespace: str, names: Iterable[str]) -> list[dict[str, Any]]:
    """The `entity_name_keys` rows that file each of `names` under its blocking keys."""
    return [
        {
            "org": org,
            "namespace": namespace,
            "kind": k.kind,
            "key": k.key,
            "clen": k.clen,
            "name": name,
        }
        for name in names
        for k in name_keys(name)
    ]


async def candidates_by_point(
    ch: _CHClient,
    *,
    org: str,
    namespace: str,
    windowed: Sequence[tuple[str, str, int]],
    plain: Sequence[tuple[str, str]],
    per_key: int = PER_KEY,
) -> list[tuple[str, str, int, str]]:
    """The (kind, key, clen, name) rows filed under the window keys `windowed` (each at
    one length) and the keys `plain` (at any length): primary-key ranges, each window
    key at each length and each other key cut at `per_key` names in key order, so a cut
    is the same on every replica and for every batch the key is read in. No FINAL: rows
    of one sort key are identical, and DISTINCT drops the copies unmerged parts hold."""
    if not windowed and not plain:
        return []
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT kind, key, clen, name FROM {KEYS}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND ((kind, key, clen) IN {{windowed:Array(Tuple(String, String, UInt16))}}
               OR (kind, key) IN {{plain:Array(Tuple(String, String))}})
        ORDER BY kind, key, clen, name
        LIMIT {{per_key:UInt32}} BY kind, key, if(kind IN {{window_kinds:Array(String)}}, clen, 0)
        """,
        params={
            "org": org,
            "ns": namespace,
            "windowed": list(windowed),
            "plain": list(plain),
            "per_key": per_key,
            "window_kinds": list(WINDOW_KINDS),
        },
    )
    return [(str(r["kind"]), str(r["key"]), int(r["clen"]), str(r["name"])) for r in rows]


async def candidates_by_range(
    ch: _CHClient, *, org: str, namespace: str, prefix: str, cap: int = RANGE_CAP
) -> list[str]:
    """The names filed under an `i` key that continues `prefix` with no `/` after it (a
    fixed prefix, so a primary-key range), the first `cap` in key order."""
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = await ch.query_all(
        f"""
        SELECT DISTINCT key, clen, name FROM {KEYS}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND kind = 'i' AND key LIKE {{longer:String}} AND key NOT LIKE {{deeper:String}}
        ORDER BY key, clen, name
        LIMIT {{cap:UInt32}}
        """,
        params={
            "org": org,
            "ns": namespace,
            "longer": f"{escaped}_%",
            "deeper": f"{escaped}%/%",
            "cap": cap,
        },
    )
    return [str(r["name"]) for r in rows]


async def insert_keys(ch: _CHClient, rows: list[dict[str, Any]]) -> None:
    """Key rows (`key_rows`), waited for: a name's keys land before its map row."""
    if rows:
        await ch.insert(KEYS, rows, settings=async_insert_settings())


async def insert_map_rows(ch: _CHClient, rows: list[dict[str, Any]]) -> None:
    """Map rows, committed; `version` defaults to the insert's nanosecond time."""
    if rows:
        await ch.insert(MAP, rows, settings=committed_insert_settings())


async def insert_decision_rows(ch: _CHClient, rows: list[dict[str, Any]]) -> None:
    """Decision rows (`decision_rows`), committed."""
    if rows:
        await ch.insert(DECISIONS, rows, settings=committed_insert_settings())
