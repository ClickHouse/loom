"""memory.redact deletes the typed record written with a redacted version of a decision,
requirement, hypothesis or experiment.

A kind's record op writes the version's row and a record of the same fields. A redaction
of a historical version reads the key's version stamps and its writer's records, names
the records of the redacted versions (`redaction_lineage.records_of_versions`) and
deletes them from the four record tables, each purge bounded by org, namespace, the
kind's schema and the key, and a decision's proposals built on them. A version of any
other memory reads no record table, a failed purge fails the redaction, and a repeat
finds nothing. The statements are read from a recording client; the integration suite
runs them.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

import server.memory.store as memory_repo
from server.core import label_scope, pg, request_work
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemoryRedactInput
from server.memory.app import curation, speaker_decisions
from server.memory.app import records as record_app
from server.memory.domain import decision_schema
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.record_kinds import KINDS, row_text
from server.memory.domain.redaction_lineage import (
    STATED_ONLY_REASONS,
    RecordStamp,
    Version,
    records_of_versions,
)
from server.memory.store import decision_purge as purge_store
from server.memory.store import pg_memory, pg_records, record_query, record_rewrites, redaction
from server.memory.store.history import HistoryTarget
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl, view

_OLD = "00000000-0000-0000-0000-0000000000a1"
_NEW = "00000000-0000-0000-0000-0000000000a2"
_MID = "00000000-0000-0000-0000-0000000000a4"
_R21 = "00000000-0000-0000-0000-0000000000b1"
_R16 = "00000000-0000-0000-0000-0000000000b3"
_R22 = "00000000-0000-0000-0000-0000000000b7"
_R32 = "00000000-0000-0000-0000-0000000000b6"
_R31 = "00000000-0000-0000-0000-0000000000b2"
_MEMORY = "00000000-0000-0000-0000-0000000000ff"
_KEY = "decision:storage:which-store"
_IDENTITY = ("acme", "team", "agent-1", "u1", "-", _KEY)
_RECORD_TABLES = (
    "loom.memory_records",
    "loom.memory_record_fields",
    "loom.memory_record_conflicts",
    "loom.memory_record_versions",
)
# A decision's purges: the proposals built on its records go before the version mirror.
_DECISION_TABLES = (*_RECORD_TABLES[:3], "loom.decision_proposals", _RECORD_TABLES[3])


def _fields(outcome: str) -> dict[str, str]:
    return {
        "category": "storage",
        "scenario": "which store holds the sessions",
        "reasoning": "it fits the write rate",
        "outcome": outcome,
    }


def _sha(outcome: str) -> str:
    return sha256_value(memory_value(_fields(outcome)))


def _heads(head: Any) -> Any:
    """A stub of `live_heads_of_key` answering the head `head` answers, under the
    version's own name alone."""

    async def heads(*_a: Any, **_k: Any) -> list[Any]:
        return [await head()]

    return heads


def _target(**over: Any) -> HistoryTarget:
    row = {
        "org": "acme",
        "memory_id": _MEMORY,
        "namespace": "team",
        "agent": "agent-1",
        "user_id": "u1",
        "session_id": "-",
        "memory_key": _KEY,
        "version": 10,
        "content_sha256": _sha("old"),
        "tags": ["decision", "decision:category:storage"],
        "memory_type": "decision",
    }
    return HistoryTarget.from_row({**row, **over})


@pytest.fixture(autouse=True)
def no_high_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither store holds a `high` version of the key whose records a purge counts:
    ClickHouse no version (`high_identity_keys`), the Postgres authority no head
    (`pg_records.high_writers`), until a test says one does."""

    async def none(org: str, namespace: str, keys: Any, **_kw: Any) -> set[Any]:
        return set()

    monkeypatch.setattr("server.memory.store.high_identity_keys", none)
    monkeypatch.setattr(pg_records, "high_writers", none)


def _live(version: int = 20, name: str = "team") -> dict[str, Any]:
    """The key's live heads by name (`KeyHeads.by_name`): one at `version` under `name`."""
    return {name: SimpleNamespace(memory_id=_MEMORY, version=version)}


def _ch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    rows_per_table: int = 2,
    old: str = json.dumps(_fields("old")),
    old_stamp: int = 11,
    new: str = json.dumps(_fields("new")),
    old_sha: str = _sha("old"),
    new_sha: str = _sha("new"),
    beside: Sequence[dict[str, Any]] = (),
    stored: str = "team",
    schema: str = "decision",
    old_red: int = 0,
    others: Sequence[dict[str, Any]] = (),
) -> RecordingCH:
    """The key's two versions, version 10 redacted when `old_red` is 1, and the versions
    `others`, stored under the name `stored`, and the two records of the `schema` kind
    written with the first two, the first stamped at `old_stamp`, and the records
    `beside`; every count twin finds `rows_per_table` rows."""
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [
            {"rid": _OLD, "schema": schema, "first_version": old_stamp, "fields": old},
            *beside,
            {"rid": _NEW, "schema": schema, "first_version": 21, "fields": new},
        ],
    )
    versions = [
        {"version": 10, "sha": old_sha, "tomb": 0, "red": old_red},
        {"version": 20, "sha": new_sha, "tomb": 0, "red": 0},
        *others,
    ]
    ch.on(
        "FROM loom.memory_versions",
        lambda _sql, params: versions if params["ns"] == stored else [],
    )
    ch.on("SELECT count() AS n", [{"n": rows_per_table}])
    ch.install(monkeypatch)
    bumps: list[tuple[str, str, str]] = []

    async def bump(org: str, namespace: str, plane: str) -> None:
        bumps.append((org, namespace, plane))

    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    ch.bumps = bumps  # type: ignore[attr-defined]
    return ch


def _table(sql: str) -> str:
    return sql.split()[2]


async def test_a_redaction_deletes_the_record_written_with_that_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the purge the fields of the redacted version stay in the four tables and
    in the proposals built on its record. Each statement is a lightweight delete bounded
    by org and namespace, by the schema in the record tables, and by the key where the
    table's sort key has it; only the record written with the redacted version is
    named, never the head's."""
    ch = _ch(monkeypatch)

    assert await curation._purge_kind_records("acme", _target(), [10], _live()) == 1

    purges = ch.statements(kind="execute")
    assert [_table(s.sql) for s in purges] == list(_DECISION_TABLES)
    for s in purges:
        assert s.sql.endswith("SETTINGS lightweight_deletes_sync = 2")
        assert "org = {org:String} AND namespace = {ns:String}" in s.sql
        assert (s.params["org"], s.params["ns"]) == ("acme", "team")
        assert s.params["ids"] == [_OLD]
    records, fields, conflicts, proposals, versions = purges
    for s in (records, fields, conflicts, versions):
        assert s.sql.startswith("DELETE FROM loom.memory_record")
        assert "schema_name IN {schemas:Array(String)}" in s.sql
        assert s.params["schemas"] == ["decision"]
    for s in (records, conflicts, proposals, versions):
        assert "memory_key = {key:String}" in s.sql and s.params["key"] == _KEY
    for s in (records, fields, versions):
        assert "record_id IN {ids:Array(UUID)}" in s.sql
    # A conflict row holds both records' values of a field: it goes by either id.
    assert "prior_record_id IN {ids:Array(UUID)}" in conflicts.sql
    assert "incoming_record_id IN {ids:Array(UUID)}" in conflicts.sql
    # A proposal built on the record holds its fields with the changes its source stated.
    assert "base_record_id IN {ids:Array(String)}" in proposals.sql
    # Each purge has a count twin over the same predicate.
    counts = ch.statements("SELECT count() AS n")
    for count, purge in zip(counts, purges, strict=True):
        where = purge.sql.split("\nWHERE ", 1)[1].split("\nSETTINGS", 1)[0]
        assert count.sql == f"SELECT count() AS n FROM {_table(purge.sql)} WHERE {where}"
    # The record read is the writer's: another writer's record of the key is no candidate.
    candidates = ch.statements("argMin(record_json, version)")[0]
    assert "identity_agent = {agent:String}" in candidates.sql
    assert "user_id = {u:String} AND session_id = {sid:String}" in candidates.sql
    assert (candidates.params["agent"], candidates.params["u"], candidates.params["sid"]) == (
        "agent-1",
        "u1",
        "-",
    )
    assert (candidates.params["ns"], candidates.params["key"]) == ("team", _KEY)
    # `decision.record` links no memory: a record a caller linked to one is its own.
    assert candidates.sql.count("AND memory_id IS NULL") == 2
    # A delete moves no write mark of its own.
    assert ch.bumps == [("acme", "team", "record")]  # type: ignore[attr-defined]


async def test_a_version_stored_in_the_shadow_purges_its_records_under_the_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A record write files a kind's record under the target whichever name holds the
    key's row. Fails when a version stored in the target's derived shadow reads and purges
    its records under the shadow's name, which holds none: the redaction then leaves the
    record's fields, the redacted text, in the four tables. The key's versions are read
    under the target alone, where the records are paired with them."""
    ch = _ch(monkeypatch, stored="team~derived")

    target = _target(namespace="team~derived")
    assert await curation._purge_kind_records("acme", target, [10], _live(name="team~derived")) == 1

    (candidates,) = ch.statements("argMin(record_json, version)")
    assert candidates.params["ns"] == "team"
    purges = ch.statements(kind="execute")
    assert [_table(s.sql) for s in purges] == list(_DECISION_TABLES)
    assert all((s.params["ns"], s.params["ids"]) == ("team", [_OLD]) for s in purges)
    assert ch.bumps == [("acme", "team", "record")]  # type: ignore[attr-defined]
    history = ch.statements("FROM loom.memory_versions")
    assert [s.params["ns"] for s in history] == ["team"]


async def test_a_record_of_the_targets_version_in_a_shadow_versions_span_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The labelled version 10 was superseded in the target by version 20, a caller's
    write that was not served it, and its tombstone copy (25) left in the shadow; version
    30 is the key's live head. Fails when the records are matched to the shadow's versions
    alone: version 20's record, stamped inside the span the redacted version and its copy
    then reach, is purged though it states another text."""
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [
            {
                "rid": _OLD,
                "schema": "decision",
                "first_version": 11,
                "fields": json.dumps(_fields("old")),
            },
            {
                "rid": _MID,
                "schema": "decision",
                "first_version": 21,
                "fields": json.dumps(_fields("mid")),
            },
            {
                "rid": _NEW,
                "schema": "decision",
                "first_version": 31,
                "fields": json.dumps(_fields("new")),
            },
        ],
    )
    by_name = {
        "team~derived": [
            {"version": 10, "sha": _sha("old"), "tomb": 0, "red": 0},
            {"version": 25, "sha": _sha("old"), "tomb": 1, "red": 0},
        ],
        "team": [
            {"version": 20, "sha": _sha("mid"), "tomb": 0, "red": 0},
            {"version": 30, "sha": _sha("new"), "tomb": 0, "red": 0},
        ],
    }
    ch.on("FROM loom.memory_versions", lambda _sql, params: by_name[params["ns"]])
    ch.on("SELECT count() AS n", [{"n": 1}])
    ch.install(monkeypatch)

    async def bump(*_a: Any) -> None:
        return None

    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    target = _target(namespace="team~derived")
    assert await curation._purge_kind_records("acme", target, [10, 25], _live(30)) == 1
    assert {tuple(s.params["ids"]) for s in ch.statements(kind="execute")} == {(_OLD,)}


async def test_a_redaction_keeps_the_record_of_the_keys_head_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The labelled version 10 and its tombstone copy 25 are in the shadow, left when a
    write that was not served version 10 stored version 20 in the target; that head's
    record was stamped at 26, after the copy, with fields its row does not state. The
    shadow holds no live head. Fails when the scrub judges the records by the shadow's
    head alone (none): the target head's record, inside the copy's open span, is
    purged."""
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [
            {
                "rid": _OLD,
                "schema": "decision",
                "first_version": 11,
                "fields": json.dumps(_fields("old")),
            },
            {
                "rid": _NEW,
                "schema": "decision",
                "first_version": 26,
                "fields": json.dumps(_fields("restated")),
            },
        ],
    )
    by_name = {
        "team~derived": [
            {"version": 10, "sha": _sha("old"), "tomb": 0, "red": 0},
            {"version": 25, "sha": _sha("old"), "tomb": 1, "red": 0},
        ],
        "team": [{"version": 20, "sha": _sha("new"), "tomb": 0, "red": 0}],
    }
    ch.on("FROM loom.memory_versions", lambda _sql, params: by_name[params["ns"]])
    ch.install(monkeypatch)
    purged: list[tuple[str, list[str]]] = []

    class _Purged(Exception):
        """Ends the scrub once the records are purged."""

    async def purge(org: str, namespace: str, key: str, ids: Any, schemas: Any) -> None:
        purged.append((namespace, list(ids)))
        raise _Purged

    async def target_head(identity: Any, key: str, **kw: Any) -> list[Any]:
        assert (identity.namespace, kw) == (
            "team~derived",
            {"scope": WHOLE_NAMESPACE, "strong": True},
        )
        return [
            SimpleNamespace(
                memory_id=_MEMORY,
                namespace="team",
                version=20,
                lock_mode="",
                lock_until=None,
                redacted_at=None,
                content_sha256=_sha("new"),
                sensitivity="",
            )
        ]

    async def no_head(*_a: Any, **_k: Any) -> None:
        return None  # the shadow's head, read again after the scrub

    async def no_rows(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def copies(*_a: Any, **_k: Any) -> list[int]:
        return [25]

    async def no_facts(*_a: Any, **_k: Any) -> int:
        return 0  # the operands' delete, which goes before the stamp

    monkeypatch.setattr(memory_repo, "live_heads_of_key", target_head)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", no_head)
    monkeypatch.setattr(memory_repo, "profile_keys_built_from", no_rows)
    monkeypatch.setattr(memory_repo, "purge_derived_facts", no_facts)
    monkeypatch.setattr(memory_repo, "redact_versions", copies)
    monkeypatch.setattr(memory_repo, "purge_kind_records", purge)
    monkeypatch.setattr("server.code.domain.index.repos.require_registry_read", lambda: None)
    with pytest.raises(_Purged):
        await curation.redact_version(
            "acme",
            _target(namespace="team~derived"),
            10,
            memory_id=_MEMORY,
            reason="pii",
            redacted_by="ops",
        )
    assert purged == [("team", [_OLD])]


async def _count_purged(
    monkeypatch: pytest.MonkeyPatch,
    versions: dict[str, list[tuple[int, str, bool]]],
    records: list[tuple[str, int, str]],
    heads: dict[str, Any],
    *,
    redacted: Sequence[int] = (10,),
    namespace: str = "team",
    scrubbed: Collection[int] = (),
    journal: dict[str, list[tuple[int, str, bool]]] | None = None,
    removed: Mapping[str, Sequence[str]] | None = None,
    writer_removed: Sequence[str] | None = None,
    high: bool = False,
    asked: list[Any] | None = None,
    head_high: bool = False,
    asked_head: list[Any] | None = None,
) -> tuple[int, list[str]]:
    """`_purge_kind_records` of the `redacted` versions stored under `namespace` (the
    target `team`'s version 10 by default, the first named the target), the key's
    `versions` by name (version, outcome, tombstoned), of which an earlier redaction
    marked those `scrubbed`, and its decision `records` (id, stamp, outcome), each
    carrying the removal entries `removed` names for it, with the live `heads` by name;
    returns the count and the ids purged. With `writer_removed`, the removal entries the
    writer's newest memory row at the key carries, which a record read judges its records
    by (`record_query.hidden_records`). With `high`, a version of that row ClickHouse
    holds is `high` (`high_identity_keys`); `asked` takes the identity keys each such read
    names. With `journal`, under the Postgres authority, whose journal holds those
    versions by name, read through `pg_memory.key_versions`; with `head_high`, the
    writer's head there is `high` (`pg_records.high_writers`), and `asked_head` takes the
    keys each such read names."""
    by_name = {
        name: [
            {"version": v, "sha": _sha(text), "tomb": int(tomb), "red": int(v in scrubbed)}
            for v, text, tomb in rows
        ]
        for name, rows in versions.items()
    }
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [
            {
                "rid": rid,
                "schema": "decision",
                "first_version": at,
                "last_version": at,
                "fields": json.dumps(_fields(t)),
                "removed": list((removed or {}).get(rid, ())),
            }
            for rid, at, t in sorted(records, key=lambda r: r[1])
        ],
    )
    ch.on("FROM loom.memory_versions", lambda _sql, params: by_name.get(params["ns"], []))
    ch.on("SELECT count() AS n", [{"n": 1}])
    writer = {"org": "acme", "namespace": "team", "agent": "agent-1", "user_id": "u1"}
    writer |= {"session_id": "-", "memory_key": _KEY}
    # The writer's row at the key, read only for a request whose scope leaves rows out.
    ch.on(
        "FROM loom.memory_records FINAL",
        lambda _sql, params: [{"rid": rid, **writer} for rid in params["ids"]],
    )

    async def label_heads(keys: Any, **_kw: Any) -> dict[Any, dict[str, Any]]:
        row = {"namespace": "team", "reach_removed": list(writer_removed or ())}
        return {k: row for k in keys}

    async def high_versions(org: str, namespace: str, keys: Any, **_kw: Any) -> set[Any]:
        assert (org, namespace) == ("acme", "team")
        assert list(keys) == [("agent-1", "u1", "-", _KEY)]
        if asked is not None:
            asked.append(list(keys))
        return set(keys) if high else set()

    async def high_heads(org: str, namespace: str, keys: Any) -> set[Any]:
        assert (org, namespace) == ("acme", "team")
        if asked_head is not None:
            asked_head.append(list(keys))
        return {("agent-1", "u1", "-", _KEY)} if head_high else set()

    monkeypatch.setattr(record_query, "label_heads_by_identity_keys", label_heads)
    monkeypatch.setattr("server.memory.store.high_identity_keys", high_versions)
    monkeypatch.setattr(pg_records, "high_writers", high_heads)
    ch.install(monkeypatch)

    async def bump(*_a: Any) -> None:
        return None

    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    if journal is not None:

        async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
            assert "(payload->'row')->>'tombstoned_at' IS NOT NULL AS tomb" in sql
            assert "(payload->'row')->>'redacted_at' IS NOT NULL AS red" in sql
            assert args[0] == "acme" and args[3:] == ("u1", "agent-1", "-", _KEY)
            return [
                {"version": v, "content_sha256": _sha(text), "tomb": tomb, "red": v in scrubbed}
                for v, text, tomb in journal.get(args[2], [])
            ]

        monkeypatch.setattr(settings, "storage_authority", "postgres")
        monkeypatch.setattr(pg, "fetch", fetch)
        _postgres_records(monkeypatch, ch)
    text = next((t for v, t, _ in versions.get(namespace, []) if v == redacted[0]), "old")
    target = _target(namespace=namespace, version=redacted[0], content_sha256=_sha(text))
    count = await curation._purge_kind_records("acme", target, list(redacted), heads)
    ids = {tuple(s.params["ids"]) for s in ch.statements(kind="execute")}
    assert len(ids) <= 1
    return count, [*next(iter(ids), ())]


def _rid(stamp: int) -> str:
    """A record id named by the stamp it was first written at."""
    return f"00000000-0000-0000-0000-{stamp:012d}"


async def _purged_in(
    monkeypatch: pytest.MonkeyPatch, *, hidden: int | None, target_head: bool
) -> tuple[int, list[str]]:
    """`_count_purged` where the target holds version 10 (record stamped at 11) and, when
    `target_head`, its live head at 30 with other text (record 31), and the shadow's live
    head is version `hidden`, with version 10's text, under a label the caller may not
    read, unless `hidden` is None."""
    team = [(10, "old", False)]
    records = [(_OLD, 11, "old")]
    heads: dict[str, Any] = {}
    shadow = []
    if hidden is not None:
        shadow.append((hidden, "old", False))
        heads.update(_live(hidden, "team~derived"))
    if target_head:
        team.append((30, "new", False))
        records.append((_NEW, 31, "new"))
        heads.update(_live(30))
    return await _count_purged(monkeypatch, {"team": team, "team~derived": shadow}, records, heads)


@pytest.mark.parametrize("target_head", [False, True], ids=["shadow_head_alone", "both_names"])
@pytest.mark.parametrize("hidden", [5, 20, 40], ids=["older", "between", "newest"])
async def test_a_shadow_head_the_caller_is_not_served_leaves_the_count_as_without_it(
    monkeypatch: pytest.MonkeyPatch, hidden: int, target_head: bool
) -> None:
    """A redaction of a plain version the caller reads, while the key's live head under
    the shadow holds the same text under a label the caller may not read, purges and
    counts what it does in a world without that head: version 10's record alone,
    whether that head is older than the redacted version, between it and the target's
    head, or newer than both. Fails when the shadow's head keeps the records of its run
    of copies across the key's names: with no head under the target, version 10's record
    is kept (0)."""
    without = await _purged_in(monkeypatch, hidden=None, target_head=target_head)
    assert without == (1, [_OLD])
    assert await _purged_in(monkeypatch, hidden=hidden, target_head=target_head) == without


@pytest.mark.parametrize("labelled", [False, True], ids=["plain_writes", "labelled_between"])
async def test_a_rewrite_of_the_heads_text_keeps_its_record_after_a_labelled_write(
    monkeypatch: pytest.MonkeyPatch, labelled: bool
) -> None:
    """Plain writes put X at the target's version 10, Y at 20 and X at 30, and a plain
    writer who does not read the label writes X again at 50, the key's live head; an
    admin redacts version 10. With `labelled_between`, a labelled write stored L in the
    shadow at 40, tombstoning the target at 41 (text X), and its writer's record of L
    landed at 42; the write at 50 tombstoned the shadow at 51. The count and the ids
    purged are those of the plain writes alone: version 10's record. The head's record
    at 52 stays though it states the redacted text, and record 42, written after version
    30 and stating no text of the target's, stays with that version."""
    team = [(10, "x", False), (20, "y", False), (30, "x", False), (50, "x", False)]
    shadow: list[tuple[int, str, bool]] = []
    records = [(_OLD, 11, "x"), (_R21, 21, "y"), (_R31, 31, "x"), (_NEW, 52, "x")]
    if labelled:
        team.insert(3, (41, "x", True))
        shadow = [(40, "l", False), (51, "l", True)]
        records.append((_MID, 42, "l"))
    versions = {"team": team, "team~derived": shadow}
    assert await _count_purged(monkeypatch, versions, records, _live(50)) == (1, [_OLD])


@pytest.mark.parametrize("labelled", ["none", "live", "restored"])
async def test_a_restatement_of_the_heads_text_keeps_its_record_beside_a_labelled_version(
    monkeypatch: pytest.MonkeyPatch, labelled: str
) -> None:
    """Plain writes put X at the target's version 10, Y at 20 and X at 30, and a plain
    writer restates X at 50, the key's live head, whose record op stamps a new record at
    52; an admin redacts version 10. With `live`, a labelled L at 40 that the restatement
    did not supersede (a kept version, or a supersede that failed) is the shadow's live
    head, and its writer's record of L landed at 42; with `restored`, a kept L at 5
    (record 6) was deleted at 45 and restored at 47 between the two target writes of X.
    The count and the ids purged are those of the plain writes alone: version 10's
    record. No version under the other name is read, so none ends the head's run of
    copies or takes the head's record at 52, which states the redacted text."""
    team = [(10, "x", False), (20, "y", False), (30, "x", False), (50, "x", False)]
    records = [(_OLD, 11, "x"), (_R21, 21, "y"), (_R31, 31, "x"), (_NEW, 52, "x")]
    heads = _live(50)
    shadow: list[tuple[int, str, bool]] = []
    if labelled == "live":
        shadow = [(40, "l", False)]
        records.append((_MID, 42, "l"))
        heads.update(_live(40, "team~derived"))
    elif labelled == "restored":
        shadow = [(5, "l", False), (45, "l", True), (47, "l", False)]
        records.append((_MID, 6, "l"))
        heads.update(_live(47, "team~derived"))
    versions = {"team": team, "team~derived": shadow}
    assert await _count_purged(monkeypatch, versions, records, heads) == (1, [_OLD])


@pytest.mark.parametrize("shadow", ["none", "unpinned", "pinned"])
async def test_a_pin_under_the_other_name_takes_no_record_from_a_restatement_there(
    monkeypatch: pytest.MonkeyPatch, shadow: str
) -> None:
    """The target holds X at version 10 (record 11), X restated at 15 (record 16) and Y at
    20, its live head (record 21); an admin redacts version 10, and its copy 15 with it.
    With `unpinned`, the shadow holds X at 5 under a label the admin does not read, its
    live head; with `pinned`, that version was pinned at 12, which stamps no record and
    is the shadow's live head. The count and the ids purged are 2, the target's records
    11 and 16, with or without the shadow and its pin: no version under the other name is
    paired with a record, so the pin takes none and leaves the redacted text in no record
    every reader of the target reads."""
    team = [(10, "x", False), (15, "x", False), (20, "y", False)]
    records = [(_OLD, 11, "x"), (_R16, 16, "x"), (_R21, 21, "y")]
    heads = _live(20)
    hidden: list[tuple[int, str, bool]] = []
    if shadow != "none":
        hidden = [(5, "x", False), *([(12, "x", False)] if shadow == "pinned" else [])]
        heads.update(_live(hidden[-1][0], "team~derived"))
    versions = {"team": team, "team~derived": hidden}
    purged = await _count_purged(monkeypatch, versions, records, heads, redacted=(10, 15))
    assert purged == (2, [_OLD, _R16])


@pytest.mark.parametrize("redacted_in", ["shadow", "target"])
async def test_a_record_of_the_text_the_targets_head_holds_stays_after_a_move(
    monkeypatch: pytest.MonkeyPatch, redacted_in: str
) -> None:
    """A declassification or a disclosure copies a shadow row to the target with no new
    record, then tombstones the row in the shadow. With `shadow`, X written in the shadow
    at 10 (its writer's record at 11) moved to the target at 20, the shadow's tombstone
    at 21; an admin who reads the label redacts version 10, and its tombstone copy with
    it. With `target`, X at the target's 10 (record 11), restated under a label in the
    shadow at 20 (its writer's record at 21), which tombstoned the target at 21, moved
    back to the target at 30, the shadow's tombstone at 31; an admin redacts version 10,
    and its tombstone copy 21. The target's live head holds X either way and both
    records state it: nothing is purged. Fails with `shadow` when a shadow redaction
    purges every record that states its text: record 11, which the target's version 20
    holds, is purged (1). Fails with `target` when the head's run of copies stops at a
    tombstone: version 10 is then no copy of the head, and record 11 is purged (1)."""
    if redacted_in == "shadow":
        team = [(20, "x", False)]
        shadow = [(10, "x", False), (21, "x", True)]
        records = [(_OLD, 11, "x")]
        heads = _live(20)
    else:
        team = [(10, "x", False), (21, "x", True), (30, "x", False)]
        shadow = [(20, "x", False), (31, "x", True)]
        records = [(_OLD, 11, "x"), (_R21, 21, "x")]
        heads = _live(30)
    versions = {"team": team, "team~derived": shadow}
    namespace = "team~derived" if redacted_in == "shadow" else "team"
    purged = await _count_purged(
        monkeypatch, versions, records, heads, redacted=(10, 21), namespace=namespace
    )
    assert purged == (0, [])


@pytest.mark.parametrize("copy", ["none", "other_text", "same_text"])
async def test_a_record_that_lands_after_a_copy_under_the_other_name_stays_with_its_version(
    monkeypatch: pytest.MonkeyPatch, copy: str
) -> None:
    """The target holds X at 10 (record 11), Y at 20 (record 21) and X restated at 30,
    its live head, whose record lands at 32: a record op writes the row, then the
    record, under no key lock. An admin redacts version 10. With `other_text`, the
    shadow holds a kept Z at 5 under a label the admin does not read, and an entity pass
    copies it at 31, between the head's row and its record; with `same_text`, the kept
    version and its copy hold X, so record 32 could be either the head's or the copy's.
    The count and the ids purged are 1, version 10's record, with record 32 kept: it goes
    with the head, the newest version under the target before it holding its text, and
    no version under the other name is paired with it."""
    team = [(10, "x", False), (20, "y", False), (30, "x", False)]
    records = [(_OLD, 11, "x"), (_R21, 21, "y"), (_R32, 32, "x")]
    heads = _live(30)
    shadow: list[tuple[int, str, bool]] = []
    if copy != "none":
        text = "z" if copy == "other_text" else "x"
        shadow = [(5, text, False), (31, text, False)]
        heads.update(_live(31, "team~derived"))
    versions = {"team": team, "team~derived": shadow}
    assert await _count_purged(monkeypatch, versions, records, heads) == (1, [_OLD])


@pytest.mark.parametrize("labelled", ["x", "z"])
async def test_a_record_beside_a_labelled_write_goes_only_with_a_version_of_its_text(
    monkeypatch: pytest.MonkeyPatch, labelled: str
) -> None:
    """The target holds X at 10 (record 11); a previous build's labelled write stores
    `labelled` in the shadow at 20 and tombstones the target at 21, and its record lands
    at 22 under the target; a plain Y at the target's 30, its live head, tombstones the
    shadow at 31. An admin who does not read the label redacts version 10, and its
    tombstone copy 21. Stating X, record 22 goes with version 10, the newest version of
    its text before it (2). Stating Z, which no version of the target holds, it was
    written beside the labelled version, which no call redacts, and stays (1): the
    redaction deletes only what its writer asked to delete. The count follows record 22's
    own text and the target's versions, both served to the admin. Fails when a record
    whose text no version holds goes with the newest live version before it: record 22,
    the live labelled decision's own, is purged (2)."""
    team = [(10, "x", False), (21, "x", True), (30, "y", False)]
    shadow = [(20, labelled, False), (31, labelled, True)]
    records = [(_OLD, 11, "x"), (_R22, 22, labelled)]
    versions = {"team": team, "team~derived": shadow}
    purged = await _count_purged(monkeypatch, versions, records, _live(30), redacted=(10, 21))
    assert purged == ((2, [_OLD, _R22]) if labelled == "x" else (1, [_OLD]))


@pytest.mark.parametrize("then", ["moved_on", "deleted"])
async def test_a_version_an_earlier_redaction_scrubbed_gives_up_its_record_later(
    monkeypatch: pytest.MonkeyPatch, then: str
) -> None:
    """X at 10 (record 11) and a pin's copy at 15, the live head: a redaction of version
    10 keeps record 11, the head's. Then Y at 20 becomes the head (`moved_on`) or a
    delete tombstones the key at 20 (`deleted`), and a redaction of version 15 names 15
    and, with no head left, the tombstone copy: version 10, scrubbed by the first call,
    is no longer of a live head's run, and record 11 goes. Fails when a version counts as
    redacted only when this call names it: record 11 is kept for good, the text of two
    redacted versions left in the record tables (0)."""
    records = [(_OLD, 11, "x")]
    redacted: tuple[int, ...] = (15,)
    first = {"team": [(10, "x", False), (15, "x", False)]}
    assert await _count_purged(monkeypatch, first, records, _live(15)) == (0, [])
    if then == "moved_on":
        team = [(10, "x", False), (15, "x", False), (20, "y", False)]
        records.append((_R21, 21, "y"))
        heads = _live(20)
    else:
        team = [(10, "x", False), (15, "x", False), (20, "x", True)]
        heads, redacted = {}, (15, 20)
    purged = await _count_purged(
        monkeypatch, {"team": team}, records, heads, redacted=redacted, scrubbed={10}
    )
    assert purged == (1, [_OLD])


async def test_a_rewrite_after_a_delete_gives_up_the_deleted_versions_record_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """X at 10 (record 11), deleted at 15, X written again at 20 (record 21), the live
    head: a redaction of version 10 names its tombstone copy 15 and keeps record 11, as
    version 10 is of the head's run of copies. Then Y at 30 becomes the head, and a
    redaction of version 20 purges records 11 and 21. Fails when a version counts as
    redacted only when this call names it: record 11 is kept (1). Fails when a delete ends
    the head's run of copies: the first call purges record 11 (1)."""
    records = [(_OLD, 11, "x"), (_R21, 21, "x")]
    team = [(10, "x", False), (15, "x", True), (20, "x", False)]
    first = await _count_purged(monkeypatch, {"team": team}, records, _live(20), redacted=(10, 15))
    assert first == (0, [])
    team.append((30, "y", False))
    records.append((_R31, 31, "y"))
    purged = await _count_purged(
        monkeypatch, {"team": team}, records, _live(30), redacted=(20,), scrubbed={10, 15}
    )
    assert purged == (2, [_OLD, _R21])


@pytest.mark.parametrize("shadow_scrubbed", [False, True], ids=["shadow_kept", "shadow_scrubbed"])
async def test_a_moved_version_redacted_after_the_head_moves_on_takes_its_record(
    monkeypatch: pytest.MonkeyPatch, shadow_scrubbed: bool
) -> None:
    """X written in the shadow at 10, its writer's record at 11, moved to the target at 20
    by a declassification, the shadow's tombstone at 21: a redaction of version 10 and
    its copy keeps record 11, as the target's live version 20 holds its text. Then Y at
    30 becomes the target's head, and a redaction of version 20 purges record 11, whether
    or not the shadow's versions read as redacted: a version under the other name is
    paired with no record. Fails when the first call purges every record stating the
    shadow's text (1). Fails with `shadow_kept` when a record is paired with the versions
    under both names: record 11 goes with the shadow's version 10, read as unredacted,
    and stays (0)."""
    records = [(_OLD, 11, "x")]
    shadow = [(10, "x", False), (21, "x", True)]
    versions = {"team": [(20, "x", False)], "team~derived": shadow}
    first = await _count_purged(
        monkeypatch, versions, records, _live(20), redacted=(10, 21), namespace="team~derived"
    )
    assert first == (0, [])
    versions["team"].append((30, "y", False))
    records.append((_R31, 31, "y"))
    scrubbed = {10, 21} if shadow_scrubbed else set()
    purged = await _count_purged(
        monkeypatch, versions, records, _live(30), redacted=(20,), scrubbed=scrubbed
    )
    assert purged == (1, [_OLD])


async def test_a_record_stamped_below_its_row_stays_with_the_later_version_of_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C at 50 (record 51), A at 100 (record 101) and B at 1000 (record 1001) from a
    faster clock, and C again at 1002, the live head, whose record is stamped at 961 on
    the writer's own clock, below A's version. An admin redacts version 50. Record 961
    could be version 50's or the head's: a live version of other text lies between
    version 50 and it, and the head holds its text, so it stays with the head.
    Fails when a record goes with the newest version at or before its stamp holding its
    text: record 961, the head's only record, is purged (2)."""
    team = [(50, "c", False), (100, "a", False), (1000, "b", False), (1002, "c", False)]
    records = [(_rid(51), 51, "c"), (_rid(101), 101, "a"), (_rid(1001), 1001, "b")]
    records.append((_rid(961), 961, "c"))
    purged = await _count_purged(monkeypatch, {"team": team}, records, _live(1002), redacted=(50,))
    assert purged == (1, [_rid(51)])


@pytest.mark.parametrize("holds", [True, False], ids=["holds_removal", "lacks_removal"])
async def test_a_purged_record_the_callers_labels_hide_is_not_counted(
    monkeypatch: pytest.MonkeyPatch, holds: bool
) -> None:
    """X at 10 (record 11, carrying the removal `user:pat`) and X again at 12, the live head
    when an earlier redaction scrubbed 10 and kept record 11 for it; Y at 20 (record 21)
    and Z at 30, the live head now (record 31). An admin redacts version 20: records 11
    and 21 go whatever the admin reads, and `records_deleted` counts record 11 only for
    an admin who holds the removal. Fails when the count takes every purged record: 2
    for an admin whose labels hide record 11."""
    team = [(10, "x", False), (12, "x", False), (20, "y", False), (30, "z", False)]
    records = [(_rid(11), 11, "x"), (_R21, 21, "y"), (_R31, 31, "z")]
    if not holds:

        async def scope(_org: str, targets: Any) -> LabelScope:
            return LabelScope(targets=tuple(targets), unheld={"team": ("user:pat",)})

        monkeypatch.setattr(label_scope, "scope", scope)
    purged = await _count_purged(
        monkeypatch,
        {"team": team},
        records,
        _live(30),
        redacted=(20,),
        scrubbed=(10,),
        removed={_rid(11): ["user:pat"]},
    )
    assert purged == (2 if holds else 1, [_rid(11), _R21])


@pytest.mark.parametrize("holds", [True, False], ids=["holds_removal", "lacks_removal"])
async def test_a_purged_record_its_writers_newer_row_hides_is_not_counted(
    monkeypatch: pytest.MonkeyPatch, holds: bool
) -> None:
    """`decision.record` writes X at 10 with record 11, which carries no removal; a later
    write of Y at 20, the live head, carries the removal `user:pat`, which a record read
    judges record 11 by (`record_query.hidden_records`). An admin redacts version 10:
    record 11 goes whatever the admin reads, and `records_deleted` counts it only for an
    admin who holds the removal. Fails when the count judges a record by its own removals
    alone: 1 for an admin that memory.record.query serves no version of record 11."""
    if not holds:

        async def scope(_org: str, targets: Any) -> LabelScope:
            return LabelScope(targets=tuple(targets), unheld={"team": ("user:pat",)})

        monkeypatch.setattr(label_scope, "scope", scope)
    purged = await _count_purged(
        monkeypatch,
        {"team": [(10, "x", False), (20, "y", False)]},
        [(_rid(11), 11, "x")],
        _live(20),
        writer_removed=["user:pat"],
    )
    assert purged == (1 if holds else 0, [_rid(11)])


@pytest.mark.parametrize(
    ("authority", "high"),
    [
        ("clickhouse", "a version ClickHouse holds"),
        ("clickhouse", ""),
        ("postgres", "a version ClickHouse holds"),
        ("postgres", "the authority's head"),
        ("postgres", "both"),
        ("postgres", ""),
    ],
)
async def test_a_purged_record_of_a_memory_with_a_high_version_is_not_counted(
    monkeypatch: pytest.MonkeyPatch, authority: str, high: str
) -> None:
    """`decision.record` writes X at 10 with record 11 and Y at 20, the live head, which
    is not `high`. The row is `high` in a version ClickHouse holds, in the authority's head
    alone (a head ClickHouse does not hold yet, deleted or not, so no live head carries
    it), in both, or in neither. An admin redacts version 10: record 11 goes, and
    `records_deleted` counts it only where the row is `high` in neither. Each call asks
    ClickHouse for the versions of the key's writer once and, under Postgres, the
    authority for the writer's head once, whatever the other answers. Fails when the count
    judges a record by the live heads, by ClickHouse's versions alone or by the
    authority's head alone, or when one read follows the other's answer."""
    team = [(10, "x", False), (20, "y", False)]
    asked: list[Any] = []
    asked_head: list[Any] = []
    purged = await _count_purged(
        monkeypatch,
        {"team": team},
        [(_rid(11), 11, "x")],
        _live(20),
        high=high in ("a version ClickHouse holds", "both"),
        asked=asked,
        head_high=high in ("the authority's head", "both"),
        asked_head=asked_head,
        journal={"team": team} if authority == "postgres" else None,
    )
    assert purged == (0 if high else 1, [_rid(11)])
    assert asked == [[("agent-1", "u1", "-", _KEY)]]
    assert asked_head == ([[_KEY]] if authority == "postgres" else [])


async def test_a_record_of_overlapping_calls_stays_with_its_unscrubbed_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """X at 10, Y at 20 from an overlapping call, a record of X that landed at 22, after
    that call's row, X again at 30 (record 31) and Z at 40, the live head (record 41). An
    admin redacts version 30. Record 22 could be version 10's, which no redaction
    scrubbed, or version 30's, so it stays. Fails when a doubtful record goes with the
    later version of its text: record 22 is purged (2)."""
    team = [(10, "x", False), (20, "y", False), (30, "x", False), (40, "z", False)]
    records = [(_R22, 22, "x"), (_R31, 31, "x"), (_rid(41), 41, "z")]
    purged = await _count_purged(monkeypatch, {"team": team}, records, _live(40), redacted=(30,))
    assert purged == (1, [_R31])


@pytest.mark.parametrize("kept", [False, True], ids=["no_shadow", "kept_shadow"])
async def test_a_kept_shadow_version_leaves_a_target_record_to_the_targets_versions(
    monkeypatch: pytest.MonkeyPatch, kept: bool
) -> None:
    """X at the target's 10, whose record a slower clock stamped at 8, below its row, and
    Y at 20, the live head (record 21); an admin redacts version 10. With `kept_shadow`,
    the shadow holds a kept X at 6 under a label the admin does not read. Record 8 goes
    with version 10 either way: it is a record of the target's, paired with the target's
    versions alone. Fails when a record is paired with the versions under both names:
    the kept version at 6 holds its text at or before its stamp and keeps it (0)."""
    versions = {"team": [(10, "x", False), (20, "y", False)]}
    if kept:
        versions["team~derived"] = [(6, "x", False)]
    heads = {**_live(20), **(_live(6, "team~derived") if kept else {})}
    records = [(_rid(8), 8, "x"), (_R21, 21, "y")]
    assert await _count_purged(monkeypatch, versions, records, heads) == (1, [_rid(8)])


@pytest.mark.parametrize("copy", [False, True], ids=["no_copy", "hidden_copy"])
async def test_a_hidden_copy_between_a_row_and_its_record_leaves_the_record_to_the_row(
    monkeypatch: pytest.MonkeyPatch, copy: bool
) -> None:
    """X at the target's 10, whose record lands at 12, and Y at 20, the live head (record
    21); an admin redacts version 10. With `hidden_copy`, the shadow holds a kept X at 5
    under a label the admin does not read, and an entity pass copies it at 11, between
    version 10's row and its record. Record 12 goes with version 10 either way. Fails
    when a record is paired with the versions under both names: the copy at 11 holds its
    text and keeps it (0)."""
    versions = {"team": [(10, "x", False), (20, "y", False)]}
    heads = _live(20)
    if copy:
        versions["team~derived"] = [(5, "x", False), (11, "x", False)]
        heads.update(_live(11, "team~derived"))
    records = [(_rid(12), 12, "x"), (_R21, 21, "y")]
    assert await _count_purged(monkeypatch, versions, records, heads) == (1, [_rid(12)])


async def test_under_postgres_a_redaction_only_the_journal_holds_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first case above under the Postgres authority, with version 10's revision and
    its redaction not yet delivered to ClickHouse: the journal's read carries each
    revision's redaction from its payload row, so version 10 counts as redacted and
    record 11 goes. Fails when the journal's versions read as unredacted (0)."""
    clickhouse: dict[str, list[tuple[int, str, bool]]] = {"team": []}
    journal = {"team": [(10, "x", False), (15, "x", False), (20, "y", False)]}
    records = [(_OLD, 11, "x"), (_R21, 21, "y")]
    purged = await _count_purged(
        monkeypatch,
        clickhouse,
        records,
        _live(20),
        redacted=(15,),
        scrubbed={10},
        journal=journal,
    )
    assert purged == (1, [_OLD])


def test_the_version_mirror_is_purged_last() -> None:
    """The record read finds a record by its version rows: purged first, a failure in a
    later table would leave rows no repeat can name."""
    scrubs = redaction.kind_record_scrubs("acme", "team", _KEY, [_NEW, _OLD], ["decision"])
    assert [s.table for s in scrubs] == list(_DECISION_TABLES)
    assert scrubs[-1].table == "loom.memory_record_versions"
    assert all(s.params["ids"] == [_OLD, _NEW] for s in scrubs)


@pytest.mark.parametrize(
    "target",
    [
        _target(memory_type="fact", tags=["team"]),
        _target(memory_type="", tags=[]),
    ],
)
async def test_a_plain_fact_reads_no_record_table(
    monkeypatch: pytest.MonkeyPatch, target: HistoryTarget
) -> None:
    """A strict client fails the test on any statement: a redaction of a memory of no
    kind pays nothing for the record purge."""
    ch = RecordingCH().install(monkeypatch)
    assert await curation._purge_kind_records("acme", target, [10], _live()) == 0
    assert ch.calls == []


@pytest.mark.parametrize(
    "target", [_target(memory_type="fact"), _target(memory_type=None, tags=[])]
)
async def test_a_row_tagged_as_a_decision_or_of_unknown_type_is_read(
    monkeypatch: pytest.MonkeyPatch, target: HistoryTarget
) -> None:
    """A row tagged `decision` is one whatever its type, and a journal revision whose
    payload was cleared names neither type nor tags: both read the key's records."""
    ch = _ch(monkeypatch)
    assert await curation._purge_kind_records("acme", target, [10], _live()) == 1
    assert [_table(s.sql) for s in ch.statements(kind="execute")] == list(_DECISION_TABLES)


def _claim(claim: str) -> dict[str, str]:
    return {"name": "cold cache", "claim": claim, "refutation_criterion": "hit rate over 0.9"}


def _claim_sha(claim: str) -> str:
    return sha256_value(row_text("hypothesis", _claim(claim)))


async def test_a_redaction_of_a_hypothesis_deletes_its_record_under_its_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the kind's schema the purge would keep every hypothesis record's text."""
    ch = _ch(
        monkeypatch,
        old=json.dumps(_claim("The cache is cold")),
        new=json.dumps(_claim("The cache is warm")),
        old_sha=_claim_sha("The cache is cold"),
        new_sha=_claim_sha("The cache is warm"),
        schema="hypothesis",
    )
    target = _target(memory_type="hypothesis", tags=[], content_sha256=_claim_sha("x"))
    assert await curation._purge_kind_records("acme", target, [10], _live()) == 1
    (read,) = ch.statements("argMin(record_json, version)")
    assert read.params["schemas"] == ["hypothesis"]
    purges = ch.statements(kind="execute")
    assert [_table(s.sql) for s in purges] == list(_RECORD_TABLES)
    assert all((s.params["schemas"], s.params["ids"]) == (["hypothesis"], [_OLD]) for s in purges)


async def test_a_revision_of_no_type_reads_every_kind_schema(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _ch(monkeypatch)
    target = _target(memory_type=None, tags=[])
    assert await curation._purge_kind_records("acme", target, [10], _live()) == 1
    (read,) = ch.statements("argMin(record_json, version)")
    assert read.params["schemas"] == sorted(spec.schema for spec in KINDS.values())
    purges = ch.statements(kind="execute")
    # The decision's schema is among them: its proposals go by the record ids alone.
    assert [_table(s.sql) for s in purges] == list(_DECISION_TABLES)
    records = [s for s in purges if _table(s.sql) in _RECORD_TABLES]
    assert all(s.params["schemas"] == read.params["schemas"] for s in records)


def test_a_kind_record_that_states_a_redacted_version_is_deleted() -> None:
    """A hypothesis record stamped after the head (an overlapping write's late record) is
    the redacted version's when its `row_text` hashes to that version's content hash; the
    head's own record stays. Read with the decision rule, its text would name no version."""
    history = [Version(10, _claim_sha("The cache is cold")), Version(20, _claim_sha("warm"))]
    late = RecordStamp(_OLD, 25, json.dumps(_claim("The cache is cold")), "hypothesis")
    head = RecordStamp(_NEW, 21, json.dumps(_claim("warm")), "hypothesis")
    assert records_of_versions(history, [10], [late, head], live=20) == [_OLD]
    as_decision = late._replace(schema="decision")
    assert records_of_versions(history, [10], [as_decision, head], live=20) == []


async def test_a_decision_without_a_record_reads_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record read is the guard: with no record of the writer under the key, the
    version history is not read and nothing is deleted."""
    ch = RecordingCH().on("argMin(record_json, version)", []).install(monkeypatch)
    assert await curation._purge_kind_records("acme", _target(), [10], _live()) == 0
    assert len(ch.calls) == 1


@pytest.mark.parametrize(
    ("target", "held"),
    [(_target(), True), (_target(memory_type="fact", tags=["team"]), False)],
    ids=["a decision with no record", "a plain fact"],
)
async def test_a_redaction_that_reads_the_record_tables_holds_its_store_figures_back(
    monkeypatch: pytest.MonkeyPatch, target: HistoryTarget, held: bool
) -> None:
    """A redaction as a request, of a decision's row with no record under the key and of a
    memory of no kind. The first holds the request's store figures back before its record
    read, as one that deletes records does; the second reads no record table and keeps
    them. Fails when the figures follow what the record read finds."""
    RecordingCH().on("argMin(record_json, version)", []).install(monkeypatch)
    with request_work.http_owner({}):
        work = request_work.begin()
        assert await curation._purge_kind_records("acme", target, [10], _live()) == 0
    assert work.store_parts_withheld is held


async def test_a_repeat_finds_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a purge the record read no longer returns the record: the repeat answers 0
    and issues no delete. A table whose count twin finds no row is not deleted from."""
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [
            {
                "rid": _NEW,
                "schema": "decision",
                "first_version": 21,
                "fields": json.dumps(_fields("new")),
            }
        ],
    )
    ch.on(
        "FROM loom.memory_versions",
        [
            {"version": 10, "sha": _sha("old"), "tomb": 0, "red": 0},
            {"version": 20, "sha": _sha("new"), "tomb": 0, "red": 0},
        ],
    )
    ch.install(monkeypatch)
    assert await curation._purge_kind_records("acme", _target(), [10], _live()) == 0
    assert ch.statements(kind="execute") == []

    empty = _ch(monkeypatch, rows_per_table=0)
    assert await curation._purge_kind_records("acme", _target(), [10], _live()) == 1
    assert empty.statements(kind="execute") == []
    assert len(empty.statements("SELECT count() AS n")) == len(_DECISION_TABLES)


async def test_a_failed_record_purge_fails_the_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """A purge that raises reaches the caller before the derived rows are purged and
    before any answer: nothing reports `redacted: true` with a record left."""
    after: list[str] = []

    async def head(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(
            memory_id=_MEMORY,
            namespace="team",
            version=20,
            lock_mode="",
            lock_until=None,
            redacted_at=None,
            content_sha256=_sha("new"),
            sensitivity="",
        )

    async def no_profiles(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def redact_versions(*_a: Any, **_k: Any) -> list[int]:
        return []

    async def no_facts(*_a: Any, **_k: Any) -> int:
        """The operand purge sends no delete here: the one that refuses is a record's."""
        return 0

    async def derivatives(*_a: Any, **_k: Any) -> list[Any]:
        after.append("derived rows")
        return []

    async def refuse(sql: str, params: Any = None, **_k: Any) -> None:
        raise RuntimeError("the delete did not finish")

    ch = _ch(monkeypatch)
    monkeypatch.setattr(ch, "execute", refuse)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", head)
    monkeypatch.setattr(memory_repo, "live_heads_of_key", _heads(head))
    monkeypatch.setattr(memory_repo, "profile_keys_built_from", no_profiles)
    monkeypatch.setattr(memory_repo, "redact_versions", redact_versions)
    monkeypatch.setattr(memory_repo, "purge_derived_facts", no_facts)
    monkeypatch.setattr(memory_repo, "key_derivative_scrubs", derivatives)
    monkeypatch.setattr("server.code.domain.index.repos.require_registry_read", lambda: None)
    monkeypatch.setattr("server.memory.domain.lock.assert_unlocked", lambda *a, **kw: None)

    with pytest.raises(RuntimeError, match="did not finish"):
        await curation.redact_version(
            "acme", _target(), 10, memory_id=_MEMORY, reason="pii", redacted_by="ops"
        )
    assert after == []
    assert ch.bumps == []  # type: ignore[attr-defined]


# The record of version 10 as a person erasure leaves a version it scrubbed: its texts
# emptied and marked scrubbed; and one marked so that still holds its text.
_SCRUBBED = json.dumps(
    {"category": "storage", "scenario": "", "reasoning": "", "outcome": "", "scrubbed": True}
)
_MARKED_ONLY = json.dumps({**_fields("old"), "scrubbed": True})


@pytest.mark.parametrize(
    ("old", "stated_only", "purged"),
    [
        (_SCRUBBED, True, 0),
        (_SCRUBBED, False, 1),
        (json.dumps(_fields("old")), True, 1),
        (_MARKED_ONLY, True, 1),
    ],
)
async def test_a_person_erasure_purges_only_the_records_stating_the_text(
    monkeypatch: pytest.MonkeyPatch, old: str, stated_only: bool, purged: int
) -> None:
    """A person erasure scrubs a kept decision's earlier version: it emptied that version's
    record in place and keeps it, so the redaction it runs purges no record a scrub left.
    A record still stating the version's text is purged whatever asked, one marked
    scrubbed included."""
    ch = _ch(monkeypatch, old=old)
    assert (
        await curation._purge_kind_records(
            "acme", _target(), [10], _live(), stated_only=stated_only
        )
        == purged
    )
    deletes = [_table(s.sql) for s in ch.statements(kind="execute")]
    assert deletes == (list(_DECISION_TABLES) if purged else [])


_BESIDE = "00000000-0000-0000-0000-0000000000a3"


@pytest.mark.parametrize(("stated_only", "purged"), [(True, 0), (False, 1)])
async def test_a_person_erasure_keeps_a_record_stamped_in_a_scrubbed_versions_span(
    monkeypatch: pytest.MonkeyPatch, stated_only: bool, purged: int
) -> None:
    """Two records stamped in version 10's span: one the erasure scrubbed, which states
    its texts no more and is paired by its stamp, and one that states a text no version
    of the key holds, which nothing ties to version 10. The erasure's redaction of
    version 10 purges neither; `memory.redact`'s purges the scrubbed one and keeps the
    other. Fails when the erasure deletes a record it kept, or when `memory.redact`
    deletes a record no version of its text ties to the redacted one."""
    beside = {"rid": _BESIDE, "schema": "decision", "first_version": 12}
    _ch(monkeypatch, old=_SCRUBBED, beside=[{**beside, "fields": json.dumps(_fields("other"))}])
    assert (
        await curation._purge_kind_records(
            "acme", _target(), [10], _live(), stated_only=stated_only
        )
        == purged
    )


_TEXTS = {10: _sha("old"), 15: _sha("other"), 20: _sha("new")}


@pytest.mark.parametrize(
    ("redacted", "stated_only", "purged"),
    [(10, False, [_OLD]), (10, True, []), (20, False, [_NEW]), (15, False, [])],
    ids=["redact_10", "erasure_10", "redact_20", "redact_other"],
)
async def test_a_record_an_erasure_scrubbed_goes_with_a_redaction_naming_its_version(
    monkeypatch: pytest.MonkeyPatch, redacted: int, stated_only: bool, purged: list[str]
) -> None:
    """A person erasure rewrites the record of version 10 it scrubs above every version
    then written and keeps the stamp the record was first written at, 11
    (`record_rewrites.delete_below`), whichever version was the head when it ran, then
    redacts version 10. The record states no text, so it is paired by that stamp, with
    version 10. Once version 30 is the head, `memory.redact` of version 10 purges it, that
    of version 20 purges version 20's record alone, that of version 15, which no record
    holds, purges none, and the erasure's own redaction of version 10 purges none. Fails
    when a scrubbed record is paired by the text it no longer states, with a version
    written after it, or with the version the erasure redacted at a redaction that names
    another."""
    ch = _ch(
        monkeypatch,
        old=_SCRUBBED,
        old_red=1,
        others=[{"version": 15, "sha": _TEXTS[15], "tomb": 0, "red": 0}],
    )
    await curation._purge_kind_records(
        "acme",
        _target(version=redacted, content_sha256=_TEXTS[redacted]),
        [redacted],
        _live(30),
        stated_only=stated_only,
    )
    assert sorted({i for s in ch.statements(kind="execute") for i in s.params["ids"]}) == purged


_WRITTEN = {
    "org": "acme",
    "namespace": "team",
    "schema_id": "00000000-0000-0000-0000-0000000000c1",
    "schema_name": "decision",
    "memory_key": _KEY,
    "identity_agent": "agent-1",
    "user_id": "u1",
    "session_id": "-",
    "created_at": datetime(2026, 1, 2, 3, 4, 5),
    "input_namespaces": ["team"],
    "label_set_id": 7,
    "reach_removed": ["removal-1"],
    "source_class": "derived",
}
_SCHEMA_FIELDS = [
    {
        "field_name": f["name"],
        "field_type": f["type"],
        "required": bool(f.get("required")),
        "enum_values": list(f.get("enum_values") or []),
    }
    for f in decision_schema.SCHEMA_FIELDS
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_erasure_rewrite_keeps_the_stamp_a_scrubbed_record_was_written_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record of version 10, first written at 11 and superseded at 21 by version 20's,
    is scrubbed by a person erasure while version 20 is the head: rewritten at 25 in the
    erasure form, on the tables and the mirror view as the schema declares them. The
    rewrite keeps the record at its first stamp, so the record read answers 11 for it, a
    `memory.redact` of version 20 once version 30 is the head takes version 20's record
    alone, no stored row of the record holds a text of version 10, the record table holds
    its row at 25 alone, the mirror's copy at 11 is that row in every other column (its
    status, label columns and creation time), and the census counts nothing left. Fails
    when the rewrite leaves the record stamped at 25, which pairs it with version 20,
    keeps a row the census counts, or writes a copy that differs from the rewrite."""
    tables = (
        "memory_records",
        "memory_record_versions",
        "memory_record_fields",
        "memory_record_conflicts",
        "decision_proposals",
        "decision_sources",
    )
    ch = KeptCH(tmp_path, *(ddl(t) for t in tables), view("memory_record_versions_mv"))
    old, new = json.dumps(_fields("old")), json.dumps(_fields("new"))
    await ch.insert(
        "loom.memory_records",
        [
            _WRITTEN | {"record_id": _OLD, "record_json": old, "status": "active", "version": 11},
            _WRITTEN
            | {"record_id": _OLD, "record_json": old, "status": "superseded", "version": 21},
            _WRITTEN | {"record_id": _NEW, "record_json": new, "status": "active", "version": 21},
        ],
    )
    stored = {"org": "acme", "namespace": "team", "schema_name": "decision", "version": 11}
    await ch.insert(
        "loom.memory_record_fields",
        [
            stored
            | {"record_id": _OLD, "field_name": name, "field_type": "string", "value_string": v}
            for name, v in _fields("old").items()
        ],
    )

    async def schema(*_a: Any) -> tuple[str, list[dict[str, Any]], dict[str, Any], str]:
        return "sid", _SCHEMA_FIELDS, {str(f["field_name"]): f for f in _SCHEMA_FIELDS}, ""

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(record_app, "_active_schema", schema)
    monkeypatch.setattr(record_app, "next_version", lambda: 25)
    monkeypatch.setattr(record_app, "get_client", lambda: ch)
    monkeypatch.setattr(record_rewrites, "_default_client", lambda: ch)
    monkeypatch.setattr(purge_store, "_default_client", lambda: ch)
    key = ("team", "agent-1", "u1", "-", _KEY)
    assert await speaker_decisions.restamp_kept("acme", key, {_OLD}, person_keys=()) == 0

    found = await redaction.kind_records(_IDENTITY, ["decision"], ch=ch)
    assert [(r.record_id, r.first_version) for r in found] == [(_OLD, 11), (_NEW, 21)]
    # The erasure redacts version 10 next (`scrub_versions`); a later redaction of
    # version 20, or of version 15, which no record holds, keeps the scrubbed record.
    history = [
        Version(10, _sha("old"), redacted=True),
        Version(15, _sha("other")),
        Version(20, _sha("new")),
        Version(30, _sha("newer")),
    ]
    assert records_of_versions(history, [20], found, live=30) == [_NEW]
    assert records_of_versions(history, [15], found, live=30) == []
    for table in ("loom.memory_records", "loom.memory_record_versions"):
        texts = await ch.query_all(
            f"SELECT record_json FROM {table} WHERE record_id = toUUID({{rid:String}})",
            {"rid": _OLD},
        )
        assert texts and all(json.loads(t["record_json"])["outcome"] == "" for t in texts)
    of_old = {"rid": _OLD}
    held = await ch.query_all(
        "SELECT version FROM loom.memory_records WHERE record_id = toUUID({rid:String})", of_old
    )
    assert [r["version"] for r in held] == [25]
    copy, head = await ch.query_all(
        "SELECT * FROM loom.memory_record_versions WHERE record_id = toUUID({rid:String})"
        " ORDER BY version",
        of_old,
    )
    assert copy == {**head, "version": 11}
    labels = ("status", "input_namespaces", "label_set_id", "reach_removed", "source_class")
    assert [copy[c] for c in labels] == ["superseded", ["team"], 7, ["removal-1"], "derived"]
    assert copy["created_at"].replace(tzinfo=None) == _WRITTEN["created_at"]
    assert await purge_store.scrub_left("acme", "team", [_KEY], [_OLD], [], [], ch=ch) == {}


async def test_under_postgres_the_journals_versions_bound_a_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The journal holds a version ClickHouse does not have yet. Its stamp is the same
    wall-clock stamp a record carries, so it ends the redacted version's span: without
    it the record written with the undelivered version would be deleted too."""
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [
            {
                "rid": _OLD,
                "schema": "decision",
                "first_version": 11,
                "last_version": 11,
                "fields": json.dumps(_fields("old")),
            },
            {
                "rid": _NEW,
                "schema": "decision",
                "first_version": 16,
                "last_version": 16,
                "fields": "{}",
            },
        ],
    )
    ch.on("FROM loom.memory_versions", [{"version": 10, "sha": _sha("old"), "tomb": 0, "red": 0}])
    ch.on("SELECT count() AS n", [{"n": 1}])
    ch.install(monkeypatch)
    asked: list[tuple[Any, ...]] = []

    async def journal(key: Any, memory_ids: Any) -> list[Version]:
        asked.append((key, list(memory_ids)))
        return [Version(10, _sha("old")), Version(15, "e" * 64), Version(20, _sha("new"))]

    async def bump(*_a: Any) -> None:
        return None

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "key_versions", journal)
    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    purged = _postgres_records(monkeypatch, ch)

    assert await curation._purge_kind_records("acme", _target(), [10], _live()) == 1
    assert asked == [(_IDENTITY, [_MEMORY])]
    assert {tuple(s.params["ids"]) for s in ch.statements(kind="execute")} == {(_OLD,)}
    assert purged == [("acme", "team", _KEY, [_OLD], ["decision"], 0)]


def _postgres_records(
    monkeypatch: pytest.MonkeyPatch,
    ch: RecordingCH,
    *,
    heads: Sequence[pg_records.Head] = (),
    pending: Sequence[dict[str, Any]] = (),
) -> list[tuple[Any, ...]]:
    """The writer's record heads and the rows its pending record jobs carry; returns each
    Postgres purge with the number of ClickHouse deletes already sent when it ran."""
    purged: list[tuple[Any, ...]] = []

    async def writer_heads(org: str, ns: str, keys: Any, schemas: Any, writer: Any) -> list:
        assert (org, ns, list(keys), writer) == ("acme", "team", [_KEY], ("agent-1", "u1", "-"))
        return list(heads)

    async def pending_records(org: str, ns: str, keys: Any, schemas: Any, writer: Any) -> list:
        assert (org, ns, list(keys), writer) == ("acme", "team", [_KEY], ("agent-1", "u1", "-"))
        return list(pending)

    async def purge(org: str, ns: str, key: str, ids: Any, schemas: Any) -> None:
        sent = len(ch.statements(kind="execute"))
        purged.append((org, ns, key, list(ids), list(schemas), sent))

    monkeypatch.setattr(pg_records, "writer_heads", writer_heads)
    monkeypatch.setattr(pg_records, "pending_records", pending_records)
    monkeypatch.setattr(pg_records, "purge_records", purge)
    return purged


async def test_under_postgres_a_record_whose_send_is_pending_is_purged_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The record written with the redacted version never reached ClickHouse: its row is
    in a pending record job, which the redaction reads and scrubs (with its head, in one
    transaction) before any ClickHouse delete. A row of a record a caller linked to a
    memory is its own and is not read."""
    ch = RecordingCH()
    new = {
        "rid": _NEW,
        "schema": "decision",
        "first_version": 21,
        "last_version": 21,
        "fields": json.dumps(_fields("new")),
    }
    ch.on("argMin(record_json, version)", [new])
    ch.on("FROM loom.memory_versions", [{"version": 10, "sha": _sha("old"), "tomb": 0, "red": 0}])
    ch.on("SELECT count() AS n", [{"n": 1}])
    ch.install(monkeypatch)

    async def journal(key: Any, memory_ids: Any) -> list[Version]:
        return [Version(10, _sha("old")), Version(20, _sha("new"))]

    async def bump(*_a: Any) -> None:
        return None

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "key_versions", journal)
    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    linked = "00000000-0000-0000-0000-0000000000b1"
    pending = [
        {"record_id": _OLD, "version": 11, "record_json": json.dumps(_fields("old")),
         "schema_name": "decision", "memory_id": None},
        {"record_id": linked, "version": 12, "record_json": json.dumps(_fields("old")),
         "schema_name": "decision", "memory_id": _MEMORY},
    ]  # fmt: skip
    # The head of the newer record, also delivered: it counts once.
    head = pg_records.Head("decision", _KEY, _NEW, None, 21, json.dumps(_fields("new")))
    purged = _postgres_records(monkeypatch, ch, heads=[head], pending=pending)

    assert await curation._purge_kind_records("acme", _target(), [10], _live()) == 1
    assert purged == [("acme", "team", _KEY, [_OLD], ["decision"], 0)]
    assert {tuple(s.params["ids"]) for s in ch.statements(kind="execute")} == {(_OLD,)}


async def test_under_postgres_the_journal_is_read_for_the_target_heads_id_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The key's history is read under the target alone, so the journal is asked for the
    redacted version's memory id and that of the target's live head: the live head in the
    shadow names no version of the target. Fails when the shadow head's id is asked too,
    which a declassified copy's versions under the target would answer."""
    ch = RecordingCH()
    old = {
        "rid": _OLD,
        "schema": "decision",
        "first_version": 11,
        "last_version": 11,
        "fields": json.dumps(_fields("old")),
    }
    ch.on("argMin(record_json, version)", [old])
    ch.on("FROM loom.memory_versions", [{"version": 10, "sha": _sha("old"), "tomb": 0, "red": 0}])
    ch.on("SELECT count() AS n", [{"n": 1}])
    ch.install(monkeypatch)
    asked: list[tuple[Any, ...]] = []

    async def journal(key: Any, memory_ids: Any) -> list[Version]:
        asked.append((key, list(memory_ids)))
        return [Version(10, _sha("old")), Version(20, _sha("new"))]

    async def bump(*_a: Any) -> None:
        return None

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "key_versions", journal)
    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    _postgres_records(monkeypatch, ch)
    shadow_head = SimpleNamespace(
        memory_id="00000000-0000-0000-0000-0000000000ee", version=30, sensitivity=""
    )
    heads = {**_live(), "team~derived": shadow_head}

    assert await curation._purge_kind_records("acme", _target(), [10], heads) == 1
    assert asked == [(_IDENTITY, [_MEMORY])]


@pytest.mark.parametrize(
    ("in_clickhouse", "in_postgres", "unheld", "counted"),
    [
        ((), ("user:pat",), ("user:pat",), 0),
        (("user:sam",), ("user:pat",), ("user:sam",), 0),
        (("user:sam",), ("user:pat",), (), 1),
    ],
    ids=["postgres_removal", "clickhouse_removal", "both_held"],
)
async def test_under_postgres_the_count_takes_the_removals_of_every_copy_of_a_record(
    monkeypatch: pytest.MonkeyPatch,
    in_clickhouse: tuple[str, ...],
    in_postgres: tuple[str, ...],
    unheld: tuple[str, ...],
    counted: int,
) -> None:
    """The record written with the redacted version 10 has a Postgres head stamped 11,
    which `pg_records.writer_heads` reads with the removal entries of its writer's memory
    row at the key, and a ClickHouse copy stamped 12. The record is purged whatever the
    admin reads, and `records_deleted` counts it only when the admin holds the removals
    of every copy. Fails when the head's removals are dropped from the read
    (`postgres_removal`), or when the copy written first stands for the record
    (`clickhouse_removal`): 1 for an admin who lacks one of them."""
    ch = RecordingCH()
    old = {
        "rid": _OLD,
        "schema": "decision",
        "first_version": 12,
        "last_version": 12,
        "fields": json.dumps(_fields("old")),
        "removed": list(in_clickhouse),
    }
    ch.on("argMin(record_json, version)", [old])
    ch.on("FROM loom.memory_versions", [{"version": 10, "sha": _sha("old"), "tomb": 0, "red": 0}])
    ch.on("SELECT count() AS n", [{"n": 1}])
    ch.install(monkeypatch)

    async def journal(key: Any, memory_ids: Any) -> list[Version]:
        return [Version(10, _sha("old")), Version(20, _sha("new"))]

    async def bump(*_a: Any) -> None:
        return None

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "w.reach_removed" in sql and args[:3] == ("acme", "team", [_KEY])
        row = {"schema_name": "decision", "memory_key": _KEY, "record_id": _OLD}
        return [
            {
                **row,
                "memory_id": None,
                "version": 11,
                "record_json": json.dumps(_fields("old")),
                "reach_removed": list(in_postgres),
            }
        ]

    async def nothing_pending(*_a: Any) -> list[dict[str, Any]]:
        return []

    purged: list[list[str]] = []

    async def purge(org: str, ns: str, key: str, ids: Any, schemas: Any) -> None:
        purged.append(list(ids))

    async def scope(_org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=tuple(targets), unheld={"team": unheld} if unheld else {})

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "key_versions", journal)
    monkeypatch.setattr(curation.namespace_write_marks, "bump", bump)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg_records, "pending_records", nothing_pending)
    monkeypatch.setattr(pg_records, "purge_records", purge)
    monkeypatch.setattr(label_scope, "scope", scope)

    assert await curation._purge_kind_records("acme", _target(), [10], _live()) == counted
    assert purged == [[_OLD]]
    assert {tuple(s.params["ids"]) for s in ch.statements(kind="execute")} == {(_OLD,)}


async def test_the_record_stamps_keep_each_record_once_at_its_first_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH()
    ch.on(
        "argMin(record_json, version)",
        [{"rid": _NEW, "schema": "decision", "first_version": 21, "last_version": 21,
          "fields": "{}"}],
    )  # fmt: skip
    ch.install(monkeypatch)
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    _postgres_records(
        monkeypatch,
        ch,
        heads=[pg_records.Head("decision", _KEY, _NEW, None, 30, "{}")],
        pending=[
            {"record_id": _OLD, "version": 25, "record_json": "{}", "schema_name": "decision",
             "memory_id": None},
            {"record_id": _OLD, "version": 11, "record_json": "{}", "schema_name": "decision",
             "memory_id": None},
        ],
    )  # fmt: skip
    stamps = await redaction.kind_records(_IDENTITY, ["decision"])
    assert [(s.record_id, s.first_version) for s in stamps] == [(_OLD, 11), (_NEW, 21)]


@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_the_current_record_stamps_hold_the_fields_of_each_records_latest_copy(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A record restamped since it was first written states its current text, as the row
    built from it does. Fails when the current read takes a record's first fields, or under
    Postgres keeps a ClickHouse copy older than the head or a pending row, or loses the
    first version an older copy holds."""
    ch = RecordingCH()
    ch.on(
        "argMax(record_json, version)",
        [
            {"rid": _OLD, "schema": "decision", "first_version": 11, "last_version": 14,
             "fields": "restamped"},
            {"rid": _NEW, "schema": "decision", "first_version": 21, "last_version": 22,
             "fields": "delivered"},
        ],
    )  # fmt: skip
    ch.install(monkeypatch)
    monkeypatch.setattr(settings, "storage_authority", authority)
    _postgres_records(
        monkeypatch,
        ch,
        heads=[pg_records.Head("decision", _KEY, _NEW, None, 30, "head")],
        pending=[
            {"record_id": _OLD, "version": 12, "record_json": "pending", "schema_name": "decision",
             "memory_id": None},
        ],
    )  # fmt: skip
    stamps = await redaction.kind_records(_IDENTITY, ["decision"], current=True)
    (read,) = ch.statements("argMax(record_json, version)")
    assert "LIMIT {lim:UInt32}" in read.sql
    held = [(s.record_id, s.first_version, s.record_json) for s in stamps]
    if authority == "postgres":
        assert held == [(_OLD, 11, "restamped"), (_NEW, 21, "head")]
    else:
        assert held == [(_OLD, 11, "restamped"), (_NEW, 21, "delivered")]


async def test_a_key_past_the_record_bound_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a key holding more records than the read's bound is read cut short,
    which would leave a record out of every match of versions to records."""
    monkeypatch.setattr(redaction, "_KEY_RECORDS_MAX", 1)
    row = {"schema": "decision", "first_version": 11, "last_version": 11, "fields": "{}"}
    ch = RecordingCH()
    ch.on("argMax(record_json, version)", [{"rid": _OLD, **row}, {"rid": _NEW, **row}])
    ch.install(monkeypatch)
    with pytest.raises(RuntimeError, match="more than 1 records"):
        await redaction.kind_records(_IDENTITY, ["decision"], current=True)
    (read,) = ch.statements("argMax(record_json, version)")
    assert read.params["lim"] == 2


async def test_clickhouse_alone_reads_and_purges_no_postgres_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def refused(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a ClickHouse-only redaction reached Postgres")

    for name in ("writer_heads", "pending_records", "purge_records"):
        monkeypatch.setattr(pg_records, name, refused)
    ch = _ch(monkeypatch)
    assert await curation._purge_kind_records("acme", _target(), [10], _live()) == 1
    assert [_table(s.sql) for s in ch.statements(kind="execute")] == list(_DECISION_TABLES)


@pytest.mark.parametrize(
    "reason", [*STATED_ONLY_REASONS, "pii", "person erasure 7", "source removal 7", ""]
)
def test_a_caller_may_not_send_an_erasure_step_scrub_reason(reason: str) -> None:
    """A redaction a restore replays keeps the records a person erasure or a source
    removal kept when its reason is theirs, so `memory.redact` refuses those reasons from
    a caller and takes any other. Fails when a caller's redaction can be replayed by
    their narrower rule."""
    body = {"org": "acme", "memory_id": _MEMORY, "version": 10, "reason": reason}
    if reason in STATED_ONLY_REASONS:
        with pytest.raises(pydantic.ValidationError, match="may not be"):
            MemoryRedactInput(**body)
    else:
        assert MemoryRedactInput(**body).reason == reason


_PURGED = [("acme", "team", _KEY, [_OLD], ("decision",))]


@pytest.mark.parametrize(
    ("reason", "old", "purges"),
    [
        ("pii|ops", json.dumps(_fields("old")), _PURGED),
        ("pii|ops", _SCRUBBED, _PURGED),
        ("person erasure|ops", _SCRUBBED, []),
        ("person erasure|ops", json.dumps(_fields("old")), _PURGED),
        ("source removal|worker:decision-cascade", _SCRUBBED, []),
        ("source removal|worker:decision-cascade", json.dumps(_fields("old")), _PURGED),
    ],
)
async def test_reconcile_runs_the_record_purge_of_a_recorded_redaction(
    monkeypatch: pytest.MonkeyPatch, reason: str, old: str, purges: list[tuple[Any, ...]]
) -> None:
    """`loom reconcile` runs a recorded redaction again through `redact_version`, so a
    redaction recorded without the purge deletes the record when it is replayed. A person
    erasure's scrub of a version of a decision it keeps, and a source removal's, purge no
    record that states no redacted text when replayed: the scrub judged each record of the
    decision by its own texts; a record still stating the version's text is purged
    whatever the reason."""
    from server.memory.app import restore_reconcile

    purged: list[tuple[Any, ...]] = []

    async def find(org: str, memory_id: str, version: int) -> HistoryTarget:
        return _target()

    async def head(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(
            memory_id=_MEMORY,
            namespace="team",
            version=20,
            lock_mode="",
            lock_until=None,
            redacted_at=None,
            content_sha256=_sha("new"),
            sensitivity="",
        )

    async def no_rows(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def no_counts(*_a: Any, **_k: Any) -> dict[str, int]:
        return {}

    async def zero(*_a: Any, **_k: Any) -> int:
        return 0

    async def purge(org: str, namespace: str, key: str, ids: Any, schemas: Any) -> None:
        purged.append((org, namespace, key, list(ids), tuple(schemas)))

    async def empty(*_a: Any, **_k: Any) -> str:
        return ""

    async def none(*_a: Any, **_k: Any) -> None:
        return None

    _ch(monkeypatch, old=old)
    monkeypatch.setattr(memory_repo, "find_history_target", find)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", head)
    monkeypatch.setattr(memory_repo, "live_heads_of_key", _heads(head))
    monkeypatch.setattr(memory_repo, "profile_keys_built_from", no_rows)
    monkeypatch.setattr(memory_repo, "redact_versions", no_rows)
    monkeypatch.setattr(memory_repo, "purge_derived_facts", none)
    monkeypatch.setattr(memory_repo, "key_derivative_scrubs", no_rows)
    monkeypatch.setattr(memory_repo, "run_scrubs", no_counts)
    monkeypatch.setattr(memory_repo, "shared_copies", no_rows)
    monkeypatch.setattr(memory_repo, "purge_kind_records", purge)
    monkeypatch.setattr(memory_repo, "delete_llm_response_cache_by_key", zero)
    monkeypatch.setattr(memory_repo, "delete_code_answers_by_key", zero)
    monkeypatch.setattr(memory_repo, "delete_ask_precedents_by_key", zero)
    monkeypatch.setattr(curation, "_live_link_inputs", empty)
    monkeypatch.setattr(curation.webhooks, "announce", zero)
    monkeypatch.setattr("server.memory.app.definition_review.redact_candidates", none)
    monkeypatch.setattr("server.memory.app.link_suggestions.scrub_redacted", zero)
    monkeypatch.setattr("server.code.domain.index.repos.require_registry_read", lambda: None)

    entry = {"org": "acme", "memory_id": _MEMORY, "version": 10, "redaction_reason": reason}
    assert await restore_reconcile.replay_redaction(entry, "clickhouse") == "redacted"
    assert purged == purges


_OTHER_WRITER = "00000000-0000-0000-0000-0000000000b1"
_OTHER_NAMESPACE = "00000000-0000-0000-0000-0000000000b2"
_OTHER_SCHEMA = "00000000-0000-0000-0000-0000000000b3"
_OTHER_KEY = "00000000-0000-0000-0000-0000000000b4"
_CALLERS = "00000000-0000-0000-0000-0000000000b5"
_SCHEMA_ID = "00000000-0000-0000-0000-0000000000c1"


def _record_rows() -> list[str]:
    """The redacted record and the head's, and one record each of another writer,
    namespace, schema and key, and one a caller linked to a memory, in every record
    table; conflict rows name the redacted record as the prior and as the incoming
    record."""
    records = [
        # record id, namespace, schema, key, agent, first version, linked memory
        (_OLD, "team", "decision", _KEY, "agent-1", 11, "NULL"),
        (_NEW, "team", "decision", _KEY, "agent-1", 21, "NULL"),
        (_OTHER_WRITER, "team", "decision", _KEY, "agent-2", 12, "NULL"),
        (_OTHER_NAMESPACE, "other", "decision", _KEY, "agent-1", 11, "NULL"),
        (_OTHER_SCHEMA, "team", "hypothesis", _KEY, "agent-1", 11, "NULL"),
        (_OTHER_KEY, "team", "decision", "decision:storage:another", "agent-1", 11, "NULL"),
        (_CALLERS, "team", "decision", _KEY, "agent-1", 12, f"'{_MEMORY}'"),
    ]
    out = []
    for rid, ns, schema, key, agent, first, linked in records:
        fields = json.dumps(_fields("new" if rid == _NEW else "old"))
        # The mirror keeps each stamp; the current table holds the newest.
        for table, versions in (
            ("memory_records", (first + 8,)),
            ("memory_record_versions", (first, first + 8)),
        ):
            for version in versions:
                out.append(
                    f"INSERT INTO loom.{table} (record_id, org, namespace, schema_id, "
                    "schema_name, memory_key, memory_id, identity_agent, user_id, session_id, "
                    f"record_json, version) VALUES ('{rid}', 'acme', '{ns}', '{_SCHEMA_ID}', "
                    f"'{schema}', '{key}', {linked}, '{agent}', 'u1', '-', '{fields}', {version})"
                )
        out.append(
            "INSERT INTO loom.memory_record_fields (org, namespace, schema_name, record_id, "
            f"field_name, field_type, value_string, version) VALUES ('acme', '{ns}', "
            f"'{schema}', '{rid}', 'outcome', 'string', 'old', {first})"
        )
    for prior, incoming, ns in (
        (_OLD, _NEW, "team"),
        (_OTHER_WRITER, _OLD, "team"),
        (_OTHER_WRITER, _NEW, "team"),
        (_OLD, _NEW, "other"),
    ):
        out.append(
            "INSERT INTO loom.memory_record_conflicts (org, namespace, schema_name, "
            "memory_key, field_name, prior_value, incoming_value, prior_record_id, "
            f"incoming_record_id) VALUES ('acme', '{ns}', 'decision', '{_KEY}', 'outcome', "
            f"'old', 'new', '{prior}', '{incoming}')"
        )
    # Proposals: two versions of one built on the redacted record, and one each built on
    # the head's record, in another namespace and under another key.
    for proposal, ns, key, base, version in (
        ("p1", "team", _KEY, _OLD, 1),
        ("p1", "team", _KEY, _OLD, 2),
        ("p2", "team", _KEY, _NEW, 1),
        ("p3", "other", _KEY, _OLD, 1),
        ("p4", "team", "decision:storage:another", _OLD, 1),
    ):
        out.append(
            "INSERT INTO loom.decision_proposals (org, namespace, agent, memory_key, "
            "proposal_id, base_record_id, record_json, said_at, doc_namespace, source_uri, "
            f"state, version) VALUES ('acme', '{ns}', 'agent-1', '{key}', '{proposal}', "
            f"'{base}', '{json.dumps(_fields('new'))}', '2026-12-01 00:00:00', 'docs', "
            f"'https://example.com/{proposal}', 'pending', {version})"
        )
    return out


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_record_read_and_each_purge_select_the_writers_records_of_the_key() -> None:
    """The statements run on the tables as the schema declares them. The read returns the
    writer's records of the key of the named kinds with their first stamps, fields and
    schema, never another writer's, namespace's, kind's or key's, and never one a caller wrote with
    a `memory_id` (`decision.record` sets none). Each purge selects every row of the
    named record and no other row; the conflict purge takes a row that names the record
    on either side, in this namespace only, and the proposal purge every version of a
    proposal of the key built on it."""
    tables = [
        ddl("memory_records"),
        ddl("memory_record_versions"),
        ddl("memory_record_fields"),
        ddl("memory_record_conflicts"),
        ddl("decision_proposals"),
    ]
    ch = LocalCH(*tables, *_record_rows())

    found = await redaction.kind_records(_IDENTITY, ["decision"], ch=ch)
    assert [(r.record_id, r.first_version) for r in found] == [(_OLD, 11), (_NEW, 21)]
    assert json.loads(found[0].record_json) == _fields("old")
    assert {r.schema for r in found} == {"decision"}
    other = await redaction.kind_records(_IDENTITY, ["hypothesis"], ch=ch)
    assert [(r.record_id, r.schema) for r in other] == [(_OTHER_SCHEMA, "hypothesis")]

    selected = {}
    for scrub in redaction.kind_record_scrubs("acme", "team", _KEY, [_OLD], ["decision"]):
        row = await ch.query_one(scrub.count_sql(), scrub.params)
        selected[scrub.table] = int(row["n"])
        every = await ch.query_one(f"SELECT count() AS n FROM {scrub.table}")
        assert int(every["n"]) > selected[scrub.table]
    assert selected == {
        "loom.memory_records": 1,
        "loom.memory_record_fields": 1,
        "loom.memory_record_conflicts": 2,
        "loom.decision_proposals": 2,
        "loom.memory_record_versions": 2,
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_key_version_read_carries_each_versions_tombstone_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The version read runs on `loom.memory_versions` as the schema declares it. It
    returns each version of the writer's key under the namespace with its hash, whether it
    deletes the key and whether a redaction scrubbed it, and no version of another writer,
    namespace or key. Fails when the read drops the redaction: version 10 then reads as
    unredacted, and a record a head kept outlives a later redaction."""
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    stamped = "'2026-12-01 00:00:00'"
    rows = []
    for ns, agent, key, version, text, tomb, red in (
        ("team", "agent-1", _KEY, 10, "old", False, True),
        ("team", "agent-1", _KEY, 15, "old", True, False),
        ("team", "agent-1", _KEY, 20, "new", False, False),
        ("team", "agent-2", _KEY, 12, "old", False, True),
        ("team~derived", "agent-1", _KEY, 13, "old", True, True),
        ("team", "agent-1", "decision:storage:another", 14, "old", False, True),
    ):
        rows.append(
            "INSERT INTO loom.memory_versions (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_id, version, content_sha256, tombstoned_at, redacted_at) "
            f"VALUES ('acme', '{ns}', '{agent}', 'u1', '-', '{key}', '{_MEMORY}', {version}, "
            f"'{_sha(text)}', {stamped if tomb else 'NULL'}, {stamped if red else 'NULL'})"
        )
    ch = LocalCH(ddl("memory_versions"), *rows)

    found = await redaction.key_versions(_IDENTITY, [_MEMORY], ch=ch)
    assert sorted(found) == [
        Version(10, _sha("old"), tombstoned=False, redacted=True),
        Version(15, _sha("old"), tombstoned=True, redacted=False),
        Version(20, _sha("new"), tombstoned=False, redacted=False),
    ]
