"""memory.redact scrubs every column that holds a version's text.

The version row carries its text in `value`, `value_json` (which the FINAL
projection renders when it is populated), `evidence`, `entities` and
`concepts`, and a reviewer's `rejection_reason` can quote it, on loom.memory
and on the memory_versions mirror. The key's
embedding and chunk rows carry the text once more, per key, and a shared copy's
`value` is rewritten with the same placeholder. A decision's typed record holds
the version's fields in the four record tables. The columns are listed in
`memory_repo.redaction`. These tests read the statements a redaction issues
from a stub client, apply their assignments to real rows, and check that no
copy of the text survives, including the row that namespace.rollback would
reinstate. CH-free.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory import store as mr
from server.memory.store import redaction
from server.memory.store.rows import MEMORY_PERSISTED_COLS
from tests.unit.clickhouse_local import CLICKHOUSE, run
from tests.unit.memory_rows import projection_row
from tests.unit.schema_ddl import column_names

SECRET = "ssn 078-05-1120"
_MID = "33333333-3333-3333-3333-333333333333"


class _StubCH:
    def __init__(self, live: dict[str, list[Any]] | None = None) -> None:
        self.statements: list[tuple[str, dict[str, Any]]] = []
        self.live = live or {}

    async def execute(self, sql: str, params: Any = None) -> None:
        self.statements.append((sql, dict(params or {})))

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        return {"n": 1}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "AS deleted" in sql:
            return []  # the key's history: no version after the redacted one
        table = "embeddings" if "memory_embeddings" in sql else "chunks"
        return [{"t": t} for t in self.live.get(table, [])]


def _table(sql: str) -> str:
    m = re.search(r"ALTER TABLE (\S+)", sql)
    assert m, sql
    return m.group(1)


def _assignments(sql: str) -> dict[str, str]:
    flat = " ".join(sql.split())
    body = flat.split(" UPDATE ", 1)[1].rsplit(" WHERE ", 1)[0]
    parts = re.split(r",\s*(?=\w+\s*=)", body)
    return {p.split("=", 1)[0].strip(): p.split("=", 1)[1].strip() for p in parts}


def _literal(expr: str) -> Any:
    if expr == "[]":
        return []
    if expr.startswith("'"):
        return expr[1:-1]
    if expr.isdigit():
        return int(expr)
    return expr  # a bound parameter; not text


async def _redact() -> list[tuple[str, dict[str, Any]]]:
    ch = _StubCH()
    await mr.redact_versions(
        ("acme", "n", "a", "u1", "-", "customer"),
        _MID,
        17,
        when=datetime(2026, 1, 1),
        reason_blob="pii|admin",
        head=None,
        ch=ch,
    )
    return ch.statements


def _stored_text_columns(table: str) -> set[str]:
    """The stored columns of a version row that hold its text or quote it."""
    return {
        c
        for c in column_names(table, materialized=False)
        if c in {"value", "value_json", "evidence", "rejection_reason", "entities", "concepts"}
    }


async def test_both_version_tables_scrub_every_text_column() -> None:
    statements = await _redact()
    assert [_table(s) for s, _ in statements] == ["loom.memory", "loom.memory_versions"]
    for sql, params in statements:
        cols = set(_assignments(sql))
        name = _table(sql).removeprefix("loom.")
        assert _stored_text_columns(name) <= cols, sorted(_stored_text_columns(name) - cols)
        assert {"redacted_at", "redaction_reason"} <= cols
        # Only the named version and its later copies on the key (none here): the other
        # versions share the memory_id.
        assert "memory_id = {mid:UUID}" in sql and "(version = {v:UInt64}" in sql
        assert (params["v"], params["last"]) == (17, 17)


async def test_a_rollback_to_a_redacted_version_never_revives_the_object() -> None:
    """namespace.rollback reinstates a mirror row through fetch_version_rows
    (hydrate) and build_memory_version_row: the new head must carry no text, and no
    reason that quotes it. The row stays rejected."""
    stored = projection_row(
        org="acme",
        namespace="shop",
        memory_key="customer",
        memory_id=_MID,
        version=17,
        value=json.dumps({"note": SECRET}),
        value_json=json.dumps({"note": SECRET}),
        evidence=f"said: {SECRET}",
        status="rejected",
        rejection_reason=f"wrong: {SECRET}",
        entities=["078-05-1120"],
        concepts=["ssn"],
    )
    sql = next(s for s, _ in await _redact() if "memory_versions" in s)
    for col, expr in _assignments(sql).items():
        if col in stored and not expr.startswith("{"):
            stored[col] = _literal(expr)
    # The mirror row as SELECT * returns it: `value` is the stored text.
    mirror_row = {k: v for k, v in stored.items() if k != "value_text"}
    reinstated = mr.build_memory_version_row(mr.rows._hydrate(mirror_row), version=99)
    assert set(reinstated) >= set(MEMORY_PERSISTED_COLS)
    assert reinstated["value_json"] in ("{}", "")
    assert reinstated["value"] == redaction.REDACTED_VALUE
    assert (reinstated["status"], reinstated["rejection_reason"]) == ("rejected", "")
    assert SECRET not in repr(reinstated)


_KEY = ("acme", "shop", "a", "u1", "-", "customer")
_TEXT_SHA, _OTHER_SHA = "a" * 64, "b" * 64
_REASON = f"wrong: {SECRET}"
# The versions of one key, in both version tables: (version, content hash, rejection
# reason, the reason of an earlier redaction or None).
_VERSIONS = (
    (1, _TEXT_SHA, "", None),  # the write a redaction names
    (2, _TEXT_SHA, _REASON, None),  # its rejection: a copy of the text, with a reason
    (3, _TEXT_SHA, _REASON, "first|admin"),  # a copy redacted with its reason left
    (4, _TEXT_SHA, "", "first|admin"),  # a copy redacted whole
    (5, _OTHER_SHA, "wrong: other text", None),  # other text, rejected for its own reason
)
# The user's profile, built from the memory: a version redacted with its reason left, and
# a version of another section not redacted yet.
_PROFILE_VERSION, _SECTION_VERSION = 6, 7
_PROFILE_MID = "44444444-4444-4444-4444-444444444444"
_SECTION_MID = "55555555-5555-5555-5555-555555555555"
_MIDS = {_PROFILE_VERSION: _PROFILE_MID, _SECTION_VERSION: _SECTION_MID}


def _version_rows(table: str) -> list[str]:
    """One insert a version of the key: loom.memory folds the rows of one insert into the
    newest. The profile versions are rows of other keys and share the last insert: as a
    part of their own they start a merge, which folds the key's versions before the read."""
    org, namespace, agent, user_id, session_id, key = _KEY
    insert = (
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, status, rejection_reason, "
        "redacted_at, redaction_reason, source_trace) VALUES "
    )
    rows = [
        f"('{org}', '{namespace}', '{agent}', '{user_id}', '{session_id}', '{key}', 'semantic', "
        f"'{redaction.REDACTED_VALUE if first else SECRET}', '{_MID}', '{sha}', {version}, "
        f"'{'active' if version == 1 else 'rejected'}', '{reason}', "
        f"{'toDateTime(1700000000)' if first else 'NULL'}, '{first or ''}', '')"
        for version, sha, reason, first in _VERSIONS
    ]
    rows[-1] += (
        f", ('{org}', '{namespace}', '-', '{user_id}', '-', 'structured_profile', 'profile', "
        f"'{redaction.REDACTED_VALUE}', '{_PROFILE_MID}', '{_OTHER_SHA}', {_PROFILE_VERSION}, "
        f"'rejected', '{_REASON}', toDateTime(1700000000), 'first|admin', "
        f"'profile.fold:structured_profile:{_MID}'), "
        f"('{org}', '{namespace}', '-', '{user_id}', '-', 'preferences', 'profile', "
        f"'quotes {SECRET}', '{_SECTION_MID}', '{_OTHER_SHA}', {_SECTION_VERSION}, 'active', "
        f"'', NULL, '', 'profile.fold:preferences:{_MID}')"
    )
    return [insert + row for row in rows]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_redaction_clears_the_reason_of_each_version_it_reaches() -> None:
    """A reviewer's reason can quote the value it rejects, so the scrub of a version
    clears it with the text, on both version tables. The redaction of the first write
    reaches the rejection that copied its text and leaves a version with other text its
    reason; every row keeps its status. A copy or a profile version that an earlier
    redaction left its reason on is scrubbed again and takes this call's reason; a copy
    redacted whole keeps its first. Fails when a scrub leaves a reason on a version it
    rewrites, when it clears the reason of a version with other text, or when a repeat
    skips a redacted copy or profile version that still holds one."""
    from tests.unit.clickhouse_local import ddl
    from tests.unit.test_profile_redaction import _StatefulLocalCH

    tables = ("memory", "memory_versions")
    ch = _StatefulLocalCH(
        *(ddl(t) for t in tables), *(row for t in tables for row in _version_rows(t))
    )
    copies = await redaction.redact_versions(
        _KEY, _MID, 1, when=datetime(2026, 1, 1), reason_blob="again|admin", head=None, ch=ch
    )
    assert copies == [2, 3, 4]
    for table in tables:
        rows = await ch.query_all(
            "SELECT version, status, rejection_reason, redaction_reason, value "
            f"FROM loom.{table} ORDER BY version"
        )
        stored = {int(r["version"]): r for r in rows}
        assert {v: r["rejection_reason"] for v, r in stored.items()} == {
            1: "",
            2: "",
            3: "",
            4: "",
            5: "wrong: other text",
            _PROFILE_VERSION: "",
            _SECTION_VERSION: "",
        }, table
        assert [r["status"] for r in rows] == ["active", *["rejected"] * 5, "active"], table
        assert {v: r["redaction_reason"] for v, r in stored.items()} == {
            1: "again|admin",
            2: "again|admin",
            3: "again|admin",
            4: "first|admin",
            5: "",
            _PROFILE_VERSION: "again|admin",
            _SECTION_VERSION: "again|admin",
        }, table
        assert stored[5]["value"] == SECRET and SECRET not in str(
            [r for v, r in stored.items() if v != 5]
        ), table


@pytest.mark.parametrize("head_live", [True, False])
async def test_derived_rows_are_purged_except_the_live_heads(head_live: bool) -> None:
    live = {"embeddings": ["the current value"], "chunks": [b"a" * 64]}
    ch = _StubCH(live)
    scrubs = await mr.key_derivative_scrubs(
        "acme",
        "shop",
        "a",
        "-",
        "-",
        "customer",
        head_live=head_live,
        through=2**63,
        ch=ch,
        set_chunks_kept=None,
    )
    counts = await mr.run_scrubs(scrubs, apply=True, ch=ch)
    assert counts == {
        "loom.memory_embeddings": 1,
        "loom.memory_chunks": 1,
        "loom.memory_code_links": 1,
    }
    emb_sql, emb_params = ch.statements[0]
    chunk_sql, chunk_params = ch.statements[1]
    links_sql, _ = ch.statements[2]
    # the suggestions deleted links kept; the live head's links are its own
    assert links_sql.startswith("ALTER TABLE loom.memory_code_links UPDATE suggestion = ''")
    # every row not made from the live head's value: superseded, deleted, not relinked yet
    assert "inputs_hash != {live:String}" in links_sql and "memory_key = {k:String}" in links_sql
    assert "tombstoned_at" not in links_sql
    # Deleted, never UPDATEd: an update of the vector table leaves patch parts.
    assert emb_sql.startswith("DELETE FROM loom.memory_embeddings")
    assert chunk_sql.startswith("DELETE FROM loom.memory_chunks")
    assert "memory_key = {k:String}" in emb_sql and "NOT IN {live:Array(String)}" in emb_sql
    assert "parent_memory_key = {k:String}" in chunk_sql
    assert "NOT IN {live:Array(FixedString(64))}" in chunk_sql
    if head_live:
        assert emb_params["live"] == ["the current value"]
        assert chunk_params["live"] == ["a" * 64]
    else:
        assert emb_params["live"] == [] and chunk_params["live"] == []


async def test_nothing_is_rewritten_where_no_row_holds_text() -> None:
    class _Empty(_StubCH):
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            return {"n": 0}

    ch = _Empty()
    scrubs = await mr.key_derivative_scrubs(
        "acme",
        "shop",
        "a",
        "-",
        "-",
        "customer",
        head_live=False,
        through=2**63,
        ch=ch,
        set_chunks_kept=None,
    )
    assert await mr.run_scrubs(scrubs, apply=True, ch=ch) == {
        "loom.memory_embeddings": 0,
        "loom.memory_chunks": 0,
        "loom.memory_code_links": 0,
    }
    assert ch.statements == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_search_row_purge_judges_by_real_hash_version_bound_and_fence() -> None:
    """A row without a real hash (none, the placeholder '0', NUL-padded or not, or one not
    in lowercase hex) is judged by its excerpt, also past the redaction's version bound,
    so the live head's text keeps its row. A real hash is judged by itself: a row stamped
    after the bound is a newer write's, unless it carries the redacted text. A fence
    stays."""
    live_sha, old_sha, redacted_sha = "a" * 64, "b" * 64, "c" * 64
    ch = _StubCH({"embeddings": ["the current value"]})
    scrubs = await mr.key_derivative_scrubs(
        "acme",
        "shop",
        "a",
        "-",
        "-",
        "customer",
        head_live=True,
        through=10,
        live_sha=live_sha,
        redacted_sha=redacted_sha,
        ch=ch,
        set_chunks_kept=None,
    )
    await mr.run_scrubs(scrubs, apply=True, ch=ch)
    emb_sql, emb_params = ch.statements[0]
    rows = [
        ("0", "the current value", 1, 1),
        ("0", "the current value", 20, 1),
        ("0", "an older value", 1, 1),
        ("0", "an older value", 20, 1),
        ("", "a pre-hash value", 20, 1),
        ("0" + "\\0" * 63, "a padded placeholder", 20, 1),
        ("A" * 64, "an uppercase digest", 20, 1),
        (live_sha, "the current value", 1, 1),
        (old_sha, "an older value", 1, 1),
        (old_sha, "a newer write", 20, 1),
        (redacted_sha, "the redacted value", 20, 1),
        ("", "", 1, 0),  # a fence: no text
    ]
    values = ", ".join(f"('{h}', '{t}', {v}, {d})" for h, t, v, d in rows)
    # The columns the purge reads, typed as loom.memory_embeddings has them (its own DDL
    # needs a full-width vector on every row).
    setup = [
        "CREATE TABLE loom.memory_embeddings (org String, namespace String, agent String, "
        "user_id String, session_id String, memory_key String, content_sha256 String, "
        "content_excerpt String, version UInt64, embedding_dim UInt16, "
        "entities Array(LowCardinality(String)), concepts Array(String)) ENGINE = Memory",
        "INSERT INTO loom.memory_embeddings SELECT 'acme', 'shop', 'a', '-', '-', 'customer', "
        f"h, t, v, d, [], [] FROM values('h String, t String, v UInt64, d UInt16', {values})",
    ]
    where = emb_sql.split("\nWHERE ", 1)[1].split("\nSETTINGS", 1)[0]
    purged = run(
        setup,
        "SELECT content_sha256 AS h, content_excerpt AS t, version AS v "
        f"FROM loom.memory_embeddings WHERE {where}",
        emb_params,
    )
    assert sorted((r["t"], int(r["v"])) for r in purged) == [
        ("a padded placeholder", 20),
        ("a pre-hash value", 20),
        ("an older value", 1),
        ("an older value", 1),
        ("an older value", 20),
        ("an uppercase digest", 20),
        ("the redacted value", 20),
    ]


def test_the_record_purge_reaches_every_table_that_holds_a_record() -> None:
    """A table with a record id column holds a decision record's fields or a copy of
    them. Each one is purged, by a lightweight delete bounded by org and namespace: a
    record table added without its purge fails here."""
    from tests.unit.schema_ddl import columns, tables

    holding = {f"loom.{t}" for t in tables() if any("record_id" in c for c in columns(t))}
    scrubs = redaction.decision_record_scrubs("acme", "shop", "customer", [_MID])
    assert {s.table for s in scrubs} == holding
    assert len(scrubs) == len(holding) == 4
    for s in scrubs:
        assert s.update == f"DELETE FROM {s.table}"
        assert s.where.startswith("org = {org:String} AND namespace = {ns:String} ")
        assert s.update_sql().endswith("SETTINGS lightweight_deletes_sync = 2")


def test_every_scrub_writes_the_one_placeholder() -> None:
    """The scrubs spell the placeholder per statement (the mutation inventory reads each
    rewrite whole); they all write the module's constant, and the authority's seals it."""
    from server.memory.domain.sealed_memory import SCRUBBED

    for sql in (redaction._MEMORY_SCRUB, redaction._VERSIONS_SCRUB, redaction._SHARED_SCRUB):
        assert f"'{redaction.REDACTED_VALUE}'" in sql
    assert SCRUBBED["value"] == redaction.REDACTED_VALUE


def test_the_authoritys_scrub_clears_the_columns_clickhouse_clears() -> None:
    """Under Postgres a redaction rewrites the heads and the journal (`pg_memory._SCRUBBED`):
    it stores, sealed, the cleared value the ClickHouse scrub writes to each of its columns
    (`sealed_memory.SCRUBBED`), and records when and why."""
    from server.memory.domain.sealed_memory import SCRUBBED
    from server.memory.store import pg_memory

    cleared = {col: _literal(v) for col, v in _assignments(redaction._MEMORY_SCRUB).items()}
    assert {c: list(v) if isinstance(v, tuple) else v for c, v in SCRUBBED.items()} == cleared
    assert cleared["rejection_reason"] == ""
    # Last, so no cleared value overwrites them.
    assert pg_memory._SCRUBBED.endswith("'redacted_at', $10::text, 'redaction_reason', $11::text)")


def test_both_stores_stamp_the_same_versions_under_the_authority() -> None:
    """A copy or a profile version redacted with its rejection reason left is scrubbed
    again in ClickHouse. No row of the authority holds such a reason, as the boot cleared
    it when it sealed them (`sealed_memory.seal_stored`): its heads and journal rewrite the
    copies and profile versions not redacted yet, and under the authority ClickHouse stamps
    only those and the named version, so both keep a redacted copy's first time and reason.
    The lease lookup of a retry reads every redacted row."""
    from server.memory.store import pg_memory

    assert redaction._REDACTED_ROWS.count(redaction._UNSCRUBBED) == 2
    for where in (pg_memory._REDACTED_HEADS, pg_memory._REDACTED):
        assert where.count(" IS NULL") == 2, where
    for where in (pg_memory._REDACTED_HEADS, pg_memory._REDACTED, pg_memory._REDACTED_EVER):
        assert "rejection_reason" not in where
    assert "redacted_at" not in pg_memory._REDACTED_EVER
    for col, call in (("redacted_at", "{ts:DateTime}"), ("redaction_reason", "{rb:String}")):
        kept = f"{col} = multiIf({redaction._NAMED}, {call}, redacted_at IS NOT NULL, {col}, "
        assert kept in redaction._MARK_FIRST_REDACTED, col


# The first redaction's stamp in the rows above, and the stamp of the call the tests make.
_FIRST, _AGAIN = (True, "first|admin"), (False, "again|admin")
_FIRST_AT = datetime.fromtimestamp(1700000000, UTC).replace(tzinfo=None)


def _authority(monkeypatch: pytest.MonkeyPatch, copies: list[int], held: list[Any]) -> None:
    """Run the next redaction under Postgres, with the authority answering `copies` and the
    stamps `held` (`pg_memory.Stamp`) once its transaction committed."""
    from server.core import pg
    from server.memory.store import pg_memory

    async def authority_redact(*_a: Any, **_k: Any) -> pg_memory.Redaction:
        return pg_memory.Redaction([], copies, held)

    async def no_wait(*_a: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "wait_out", no_wait)
    monkeypatch.setattr(pg_memory, "redact", authority_redact)


async def _redact_under_the_authority(
    monkeypatch: pytest.MonkeyPatch, stamps: dict[int, tuple[bool, str]]
) -> dict[str, dict[int, Any]]:
    """Redact version 1 of `_version_rows` under Postgres, with the authority holding
    `stamps` (by version) once its transaction committed; it hands over those that are not
    this call's, as `pg_memory.redact` does. Each table's rows other than version 5 by
    version, with their rejection reason and stamp."""
    from server.memory.store import pg_memory
    from tests.unit.clickhouse_local import ddl
    from tests.unit.test_profile_redaction import _StatefulLocalCH

    held = [
        pg_memory.Stamp(_MIDS.get(v, _MID), v, _FIRST_AT, reason)
        for v, (first, reason) in stamps.items()
        if first
    ]
    _authority(monkeypatch, [2, 3, 4], held)
    tables = ("memory", "memory_versions")
    ch = _StatefulLocalCH(
        *(ddl(t) for t in tables), *(row for t in tables for row in _version_rows(t))
    )
    await redaction.redact_versions(
        _KEY, _MID, 1, when=datetime(2026, 1, 1), reason_blob="again|admin", head=None, ch=ch
    )
    out = {}
    for table in tables:
        rows = await ch.query_all(
            "SELECT version, rejection_reason, redaction_reason, toUnixTimestamp(redacted_at) "
            f"AS at FROM loom.{table} ORDER BY version"
        )
        out[table] = {
            int(r["version"]): (
                r["rejection_reason"],
                (int(r["at"]) == 1700000000, r["redaction_reason"]),
            )
            for r in rows
            if int(r["version"]) != 5
        }
    return out


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_under_the_authority_a_redacted_copy_keeps_its_first_time_and_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres the authority's rows of a copy an earlier redaction left its reason
    on hold no reason (the boot cleared it), so the authority does not stamp them again:
    ClickHouse clears the reason it holds and keeps the copy's first time and reason, as
    the authority does. The named version, an unredacted copy and an unredacted profile
    version take this call's. Fails when the two stores answer a different redaction for
    one version."""
    held = {
        1: _AGAIN,
        2: _AGAIN,
        3: _FIRST,
        4: _FIRST,
        _PROFILE_VERSION: _FIRST,
        _SECTION_VERSION: _AGAIN,
    }
    for table, stored in (await _redact_under_the_authority(monkeypatch, held)).items():
        assert {v: reason for v, (reason, _) in stored.items()} == dict.fromkeys(held, ""), table
        assert {v: stamp for v, (_, stamp) in stored.items()} == held, table


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_retry_carries_the_authoritys_first_stamp_to_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The authority committed a redaction and its ClickHouse step failed, so the
    authority holds the first call's time and reason for the copy and the profile version
    ClickHouse has not redacted yet. The retry stamps them in ClickHouse with the
    authority's first stamp, not its own; the named version takes the retry's in both
    stores. Fails when ClickHouse stamps either with the retry's time and reason, or keys
    the authority's stamps by another memory's id."""
    held = {
        1: _AGAIN,
        2: _FIRST,
        3: _FIRST,
        4: _FIRST,
        _PROFILE_VERSION: _FIRST,
        _SECTION_VERSION: _FIRST,
    }
    for table, stored in (await _redact_under_the_authority(monkeypatch, held)).items():
        assert {v: stamp for v, (_, stamp) in stored.items()} == held, table


# A reason of the longest kind a redaction stores (`reason[:512] + '|' + by[:128]`).
_LONG_REASONS = ("r" * 512 + "|" + "a" * 128, "s" * 512 + "|" + "b" * 128)
# Versions are nanosecond times: the memory's named version, and its profile's first.
_NAMED_VERSION, _NS_VERSION = 1765966000000000000, 1765966796000000000
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, memory_id, "
    "content_sha256, version, source_trace, redacted_at, redaction_reason"
)
_CALL = (1767225600, "again|admin")  # the stamp of the call the tests make: 2026-01-01


def _many_versions(copies: int, profile: int, *, scrubbed: bool = False) -> list[str]:
    """Each version table's rows: the memory's named version, `copies` later copies of its
    text at the versions after it on the key, and `profile` versions of the user's profile
    built from the memory, from `_NS_VERSION` on. With `scrubbed`, ClickHouse holds the
    profile versions scrubbed, stamped with one of `_LONG_REASONS` in turn
    (`_alternating`)."""
    org, namespace, agent, user_id, session_id, key = _KEY
    profile_value, stamp = f"quotes {SECRET}", "NULL, ''"
    if scrubbed:
        reasons = f"['{_LONG_REASONS[0]}', '{_LONG_REASONS[1]}']"
        profile_value = redaction.REDACTED_VALUE
        stamp = f"toDateTime(1700000000 + number % 2), {reasons}[number % 2 + 1]"
    return [
        statement
        for t in ("memory", "memory_versions")
        for statement in (
            f"INSERT INTO loom.{t} ({_COLUMNS}) SELECT '{org}', '{namespace}', '{agent}', "
            f"'{user_id}', '{session_id}', '{key}', 'semantic', '{SECRET}', '{_MID}', "
            f"'{_TEXT_SHA}', {_NAMED_VERSION} + number, '', NULL, '' FROM numbers({1 + copies})",
            f"INSERT INTO loom.{t} ({_COLUMNS}) SELECT '{org}', '{namespace}', '-', "
            f"'{user_id}', '-', 'structured_profile', 'profile', '{profile_value}', "
            f"'{_PROFILE_MID}', '{_OTHER_SHA}', {_NS_VERSION} + number, "
            f"'profile.fold:structured_profile:{_MID}', {stamp} FROM numbers({profile})",
        )
    ]


def _alternating(profile: int) -> dict[int, tuple[int, str]]:
    """Two first calls' stamps, in seconds, in turn over the profile versions."""
    return {_NS_VERSION + n: (1700000000 + n % 2, _LONG_REASONS[n % 2]) for n in range(profile)}


def _stamps_of(held: dict[int, tuple[int, str]]) -> list[Any]:
    """`held` as the authority hands it over (`pg_memory.Stamp`)."""
    from server.memory.store import pg_memory

    return [
        pg_memory.Stamp(_PROFILE_MID, v, datetime.fromtimestamp(at, UTC).replace(tzinfo=None), r)
        for v, (at, r) in held.items()
    ]


async def _redact_many(
    monkeypatch: pytest.MonkeyPatch,
    setup: list[str],
    copies: list[int],
    held: dict[int, tuple[int, str]],
) -> tuple[Any, dict[str, dict[tuple[str, int], tuple[int, str]]]]:
    """Redact the memory's named version in `setup` under Postgres, the authority answering
    `copies` and holding the first stamp `held` names for each profile version (by version).
    The client, and each table's stamps by (memory_key, version)."""
    from tests.unit.clickhouse_local import ddl
    from tests.unit.test_profile_redaction import _StatefulLocalCH

    _authority(monkeypatch, copies, _stamps_of(held))
    tables = ("memory", "memory_versions")
    ch = _StatefulLocalCH(*(ddl(t) for t in tables), *setup)
    await redaction.redact_versions(
        _KEY,
        _MID,
        _NAMED_VERSION,
        when=datetime(2026, 1, 1),
        reason_blob="again|admin",
        head=None,
        ch=ch,
    )
    out = {}
    for table in tables:
        rows = await ch.query_all(
            "SELECT memory_key, version, toUnixTimestamp(redacted_at) AS at, redaction_reason, "
            f"value FROM loom.{table}"
        )
        assert SECRET not in str(rows), table
        out[table] = {
            (r["memory_key"], int(r["version"])): (int(r["at"]), r["redaction_reason"])
            for r in rows
        }
    return ch, out


def _assert_stamped(
    stored: dict[str, dict[tuple[str, int], tuple[int, str]]],
    copies: int,
    held: dict[int, tuple[int, str]],
) -> None:
    """The memory's versions carry the call's stamp, and each profile version its own."""
    for table, stamps in stored.items():
        mine = {v: s for (k, v), s in stamps.items() if k == _KEY[-1]}
        profile = {v: s for (k, v), s in stamps.items() if k != _KEY[-1]}
        assert set(mine.values()) == {_CALL}, table
        assert profile == {v: held[v] for v in profile}, table
        # loom.memory keeps the newest version of each key.
        many = table == "memory_versions"
        assert (len(mine), len(profile)) == ((1 + copies, len(held)) if many else (1, 1)), table


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_retry_over_thousands_of_versions_binds_fields_that_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redaction reaches every later copy of the memory on its key (each touch, lock and
    verification writes one) and every profile version built from it, and a retry after a
    failed ClickHouse step hands ClickHouse the authority's first stamp for each profile
    version. With thousands of each and reasons of the longest kind, every bound field stays
    within `ch_params.FIELD_BYTES` (ClickHouse refuses a form field past its limit), every
    copy takes the call's stamp and every profile version its own. Fails when the copies or
    the stamps go in one field, or when a statement other than the last stamps rows it holds
    no stamp for."""
    from server.core import ch_params

    copies, held = 7000, _alternating(3000)
    ch, stored = await _redact_many(
        monkeypatch,
        _many_versions(copies, len(held)),
        [_NAMED_VERSION + n for n in range(1, 1 + copies)],
        held,
    )
    assert max(len(b.encode()) for b in ch.bound) <= ch_params.FIELD_BYTES
    assert len(ch.executed) > 2  # the stamps took more than one statement per table
    _assert_stamped(stored, copies, held)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_many_distinct_reasons_bind_in_fields_that_fit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Profile versions stamped by many earlier redactions hand ClickHouse as many distinct
    reasons, more of the longest kind than one field holds: they split over statements, each
    version keeping its own. Fails when every distinct reason goes in one field."""
    from server.core import ch_params

    held = {
        _NS_VERSION + n: (1700000000 + n, f"{n:03}" + "r" * 509 + "|" + "a" * 128)
        for n in range(120)
    }
    ch, stored = await _redact_many(monkeypatch, _many_versions(0, len(held)), [], held)
    assert max(len(b.encode()) for b in ch.bound) <= ch_params.FIELD_BYTES
    # Two sets of reasons. loom.memory keeps the newest profile version alone, which the
    # last set stamps: the first holds no row there.
    tables = ["loom.memory", "loom.memory_versions", "loom.memory_versions"]
    assert sorted(_table(sql) for sql in ch.executed) == tables
    _assert_stamped(stored, 0, held)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_set_of_stamps_with_no_row_to_scrub_runs_no_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The authority hands over the stamps of every profile version an earlier redaction
    reached, which ClickHouse has scrubbed already. Each set of them but the last is counted
    and runs no mutation when none of its rows is left to scrub: the request waits on one
    mutation per table, as for a single set, and every version keeps its stamp. Fails when
    such a set runs its mutation."""
    held = _alternating(3000)
    ch, stored = await _redact_many(
        monkeypatch, _many_versions(0, len(held), scrubbed=True), [], held
    )
    assert len(redaction._held_params(_stamps_of(held))) > 1
    assert len(ch.executed) == 2
    _assert_stamped(stored, 0, held)


def test_a_version_served_from_clickhouse_for_a_cleared_payload_is_scrubbed_alike() -> None:
    """A redacted revision whose payload is cleared serves ClickHouse's copy scrubbed
    (`pg_memory._scrubbed`): every column the authority's scrub clears is cleared there
    too, so a column added to one scrub and not the other fails here."""
    from server.memory.domain.sealed_memory import SCRUBBED
    from server.memory.store import pg_memory
    from tests.unit.memory_rows import memory_head

    # Every column the scrub clears holds the secret, whatever its type.
    text = {
        col: ["hunter2"]
        if isinstance(v, tuple)
        else '{"text": "hunter2"}'
        if col == "value"
        else "hunter2"
        for col, v in SCRUBBED.items()
    }
    copy = memory_head(org="o", namespace="n", **text)
    out = pg_memory._scrubbed(
        copy, {"redacted_at": "2026-02-01T00:00:00", "redaction_reason": "leak"}
    ).model_dump()
    for col in SCRUBBED:
        assert "hunter2" not in str(out[col]), col
    assert out["value_text"] == redaction.REDACTED_VALUE
    assert out["redaction_reason"] == "leak"
