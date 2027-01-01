"""loom.memory_ask_precedents — reusable synthesized answers.

One row per (org, namespace, precedent_key). `lookup` reads the newest
version; `evidence_for` hashes a synthesis window against loom.memory;
`record_classes` reads the classes of the typed records a window holds;
`store` writes a fresh precedent; `touch` bumps the reuse counter as a new
version. Every write is best-effort and off the request path.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from server.core import label_scope, request_work
from server.core.datetimes import naive_utc_now
from server.core.hashing import hash_text
from server.core.naming import target_of
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain.precedents import Evidence, Precedent, row_sha256
from server.memory.store.reads import CURRENT_ROWS
from server.memory.store.sql import probationary_sql

TABLE = "loom.memory_ask_precedents"


async def evidence_for(
    org: str,
    idents: list[tuple[str, str]],
    *,
    hold_unattested: bool = False,
    ch: _CHClient | None = None,
) -> Evidence:
    """Current content_sha256 of every live (namespace, memory_key) in
    `idents` the request may read. A superseded row answers a hash of that with the row that
    replaced it and the day (`row_sha256`), and a row past its expiry or its stated validity is
    not live, as for a search (`CURRENT_ROWS`). A pair with no such row is absent from the result,
    which the validity check reads as a changed window. A pair in a derived shadow is read
    under its target's scope on `loom.memory`, as the search legs read it: the shadow's
    label sets the request holds, and the request's own rows of a set it reads on its own
    rows alone (`LabelScope.own_only`, per-item `own`), but no version an open publication
    request lets in, which no search serves. With `hold_unattested`, a pair one of whose
    rows memory.ask's probation holds out (`probationary_sql`, read in the same statement,
    for a row past its expiry or its stated validity too) is absent too, whatever the
    pair's other rows hold: the pair names a key, not one identity's row at it, so a
    window that held one such row cannot be told from one that read another identity's row
    there. A key is no prefix of the sort key past the namespace, so the read scans the
    namespaces by their names and holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    if not idents:
        return Evidence({})
    ch = ch or _default_client()
    namespaces = sorted({target_of(ns) for ns, _k in idents})
    params: dict[str, Any] = {"org": org, "keys": sorted({k for _ns, k in idents})}
    label = label_scope.without_requested(await label_scope.scope(org, namespaces))
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    # Under the hold a row probation holds is read whatever its time: its pair is absent.
    in_time = f"({CURRENT_ROWS})"
    if hold_unattested:
        in_time = f"({in_time} OR {probationary_sql()})"
    rows = await ch.query_all(
        f"""
        SELECT namespace, memory_key, content_sha256, {probationary_sql()} AS held,
               if(status = 'superseded', concat(superseded_by, ' ', substring(toString(
                   coalesce(invalid_at, updated_at, created_at)), 1, 10)), '') AS replaced
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND {names}
          AND memory_key IN {{keys:Array(String)}}
          AND tombstoned_at IS NULL
          AND redacted_at IS NULL
          AND {in_time}
        """,
        params=params,
    )
    wanted = set(idents)
    out: dict[tuple[str, str], str] = {}
    held: set[tuple[str, str]] = set()
    for r in rows:
        ident = (str(r.get("namespace") or ""), str(r.get("memory_key") or ""))
        if ident in wanted:
            # `replaced`: the row a superseded row names and the day of the instant
            # `dedup.superseded_successors` reads, which is the day the row's line prints.
            out[ident] = row_sha256(
                hash_text(r.get("content_sha256")), str(r.get("replaced") or "")
            )
            if hold_unattested and r.get("held"):
                held.add(ident)
    return Evidence({i: h for i, h in out.items() if i not in held})


def _schema_and_id(key: str) -> tuple[str, str] | None:
    """The schema and the record id a hit key of the form `record:<schema>:<id>` names,
    the id spelled as ClickHouse spells it; None for any other key."""
    head, _, rest = key.partition(":")
    schema, _, record_id = rest.rpartition(":")
    if head != "record" or not schema:
        return None
    try:
        return schema, str(UUID(record_id))
    except ValueError:
        return None


async def record_classes(
    org: str,
    namespaces: Iterable[str],
    keys: Iterable[str],
    *,
    ch: _CHClient | None = None,
) -> dict[str, list[str]]:
    """The classes the active typed records at `keys` store ('' for a record that stores
    none), by key, among the records the request may read in `namespaces`: each
    namespace's target under its label scope, as `evidence_for` reads a pair. A key is a
    record's memory key, or `record:<schema>:<id>` for a record that names none, as the
    record leg keys its hits. A key with no such record is absent. One statement, one row
    a key, which scans the namespaces' records by their names (a key follows the schema in
    the sort key), so it holds the request's store figures back by its scope
    (`request_work.withhold_store_parts_under`)."""
    wanted = set(keys)
    if not wanted:
        return {}
    ch = ch or _default_client()
    lone = [named for key in wanted if (named := _schema_and_id(key))]
    # A record that names no memory key stores '' there, and is found by its schema and
    # id: with the namespace and that key, the whole of the table's sort key.
    params: dict[str, Any] = {
        "org": org,
        "keys": sorted(wanted | ({""} if lone else set())),
        "schemas": sorted({schema for schema, _ in lone}),
        "ids": sorted({record_id for _, record_id in lone}),
    }
    label = await label_scope.scope(org, sorted({target_of(ns) for ns in namespaces}))
    await request_work.withhold_store_parts_under(org, label)
    names = label_scope.namespaces_sql(label, params)
    rows = await ch.query_all(
        f"""
        SELECT if(memory_key = '',
                  concat('record:', toString(schema_name), ':', toString(record_id)),
                  memory_key) AS evidence_key,
               groupUniqArray(toString(source_class)) AS classes
        FROM loom.memory_records FINAL
        WHERE org = {{org:String}}
          AND {names}
          AND memory_key IN {{keys:Array(String)}}
          AND (memory_key != ''
               OR (schema_name IN {{schemas:Array(String)}} AND record_id IN {{ids:Array(UUID)}}))
          AND status = 'active'
          AND tombstoned_at IS NULL
        GROUP BY evidence_key
        """,
        params=params,
    )
    return {
        key: [str(named) for named in r.get("classes") or ()]
        for r in rows
        if (key := str(r.get("evidence_key") or "")) in wanted
    }


async def lookup(
    org: str, namespace: str, precedent_key: str, *, ch: _CHClient | None = None
) -> Precedent | None:
    ch = ch or _default_client()
    row = await ch.query_one(
        f"""
        SELECT precedent_key, question, answer, cited_keys, window_namespaces,
               window_keys, window_sha256, synth_model, reuse_count, created_at,
               retrieved_at
        FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND precedent_key = {{pk:String}}
        LIMIT 1
        """,
        params={"org": org, "ns": namespace, "pk": precedent_key},
    )
    if not row:
        return None
    created = row.get("created_at")
    if isinstance(created, datetime) and created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    retrieved = row.get("retrieved_at")
    if isinstance(retrieved, datetime) and retrieved.tzinfo is None:
        retrieved = retrieved.replace(tzinfo=UTC)
    return Precedent(
        # FixedString(64) reads back as bytes; str(b"…") is the repr, 66
        # characters long, which does not fit the column on a touch.
        precedent_key=hash_text(row.get("precedent_key")) or precedent_key,
        question=str(row.get("question") or ""),
        answer=str(row.get("answer") or ""),
        cited_keys=[str(k) for k in (row.get("cited_keys") or [])],
        evidence=Evidence.from_columns(
            [str(x) for x in (row.get("window_namespaces") or [])],
            [str(x) for x in (row.get("window_keys") or [])],
            [str(x) for x in (row.get("window_sha256") or [])],
        ),
        synth_model=str(row.get("synth_model") or ""),
        reuse_count=int(row.get("reuse_count") or 0),
        created_at=created if isinstance(created, datetime) else None,
        retrieved_at=retrieved if isinstance(retrieved, datetime) else None,
    )


async def store(
    *,
    org: str,
    namespace: str,
    precedent_key: str,
    question: str,
    shape_sha256: str,
    answer: str,
    cited_keys: list[str],
    evidence: Evidence,
    synth_model: str = "",
    retrieved_at: datetime | None = None,
    ch: _CHClient | None = None,
) -> None:
    ch = ch or _default_client()
    nss, keys, hashes = evidence.columns()
    row: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "precedent_key": precedent_key,
        "question": question,
        "shape_sha256": shape_sha256 or "",
        "answer": answer,
        "cited_keys": list(cited_keys),
        "window_namespaces": nss,
        "window_keys": keys,
        "window_sha256": hashes,
        "synth_model": synth_model or "",
        "reuse_count": 0,
        "last_reused_at": None,
    }
    # The moment the window was retrieved: the fast path compares the
    # namespace write marks against it. Absent = never fast.
    if retrieved_at is not None:
        row["retrieved_at"] = retrieved_at.astimezone(UTC).replace(tzinfo=None)
    # Committed, not batched: the answer quotes memory content, and this write runs
    # after the request, where no erasure waits for it. A batch wait would widen the
    # window in which a precedent lands after an erasure removed its sources.
    await ch.insert(TABLE, [row])


async def touch(
    *,
    org: str,
    namespace: str,
    prec: Precedent,
    shape_sha256: str = "",
    retrieved_at: datetime | None = None,
    ch: _CHClient | None = None,
) -> None:
    """Record one reuse as a newer version of the same row. `created_at` is
    carried over so the TTL and the max-age check keep counting from the
    answer's birth, not from its last use. `retrieved_at`, when given, is
    the time of the retrieval that just proved the window byte-identical:
    the proof holds as of that retrieval, so the fast path may measure the
    marks against it from now on."""
    ch = ch or _default_client()
    nss, keys, hashes = prec.evidence.columns()
    row: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "precedent_key": prec.precedent_key,
        "question": prec.question,
        "shape_sha256": shape_sha256 or "",
        "answer": prec.answer,
        "cited_keys": list(prec.cited_keys),
        "window_namespaces": nss,
        "window_keys": keys,
        "window_sha256": hashes,
        "synth_model": prec.synth_model,
        "reuse_count": int(prec.reuse_count) + 1,
        "last_reused_at": naive_utc_now(),
    }
    if prec.created_at is not None:
        row["created_at"] = prec.created_at.astimezone(UTC).replace(tzinfo=None)
    fresh_at = retrieved_at or prec.retrieved_at
    if fresh_at is not None:
        row["retrieved_at"] = fresh_at.astimezone(UTC).replace(tzinfo=None)
    # Committed, as in `store`.
    await ch.insert(TABLE, [row])
