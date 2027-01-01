"""The decision purge's reads by memory id (real SQL on clickhouse-local): the ids of a
purge a row of the namespace at another key holds (`ids_at_other_keys`), which every step
by id then skips, and the residue check's count of the rows each table a delete by id
takes (`residue` with `by_id`); the read of the versions of a decision under its other
name that a version plan redacts (`versions_stating`); and the reads of what a whole
decision stated that a delete redacts there (`decision_purge.stated_by_key`)."""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.core.naming import shadow_of
from server.memory.app import decision_purge
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import decision_purge as store
from server.memory.store import records
from tests.unit import clickhouse_local

needs_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)

ORG, NS, KEY = "o", "acl-team", "decision:aaaaaaaaaaaaaaaa~0123456789abcdef"
OTHER_KEY = "decision:bbbbbbbbbbbbbbbb~0123456789abcdef"


def _row(key: str, memory_id: str, *, namespace: str = NS, **over: Any) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": namespace,
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_id": memory_id,
        "value": "We retry three times.",
        "version": 1,
        **over,
    }


@needs_clickhouse
async def test_the_ids_a_row_at_another_key_holds_are_found_in_any_version(
    tmp_path: Path,
) -> None:
    """Of a purge's ids, those a row of the namespace at a key outside the purge holds: a
    head, a tombstone, or a version only the history holds. An id held only at the purged
    keys, or at another key of another namespace, is not. Fails when a decision living on
    at another key is missed, whose reviews and rows by id the purge would then take."""
    ch = clickhouse_local.KeptCH(
        tmp_path, clickhouse_local.ddl("memory"), clickhouse_local.ddl("memory_versions")
    )
    own, head, tombstone, history, apart = (str(uuid.uuid4()) for _ in range(5))
    await ch.insert(
        "loom.memory",
        [
            _row(KEY, own),
            _row(OTHER_KEY, head),
            _row("decision:c", tombstone, tombstoned_at="2026-06-02 00:00:00"),
            _row(OTHER_KEY, apart, namespace="other"),
        ],
    )
    await ch.insert("loom.memory_versions", [_row(KEY, own), _row("decision:d", history)])
    ids = {own, head, tombstone, history, apart}
    found = await store.ids_at_other_keys(ORG, NS, [KEY], ids, ch=ch)  # type: ignore[arg-type]
    assert found == {head, tombstone, history}
    assert await store.ids_at_other_keys(ORG, NS, [KEY], set(), ch=ch) == set()  # type: ignore[arg-type]


@needs_clickhouse
async def test_the_residue_by_id_counts_every_table_a_delete_by_id_takes(tmp_path: Path) -> None:
    """A key whose ids the caller read from its edges, no version holding them: each table
    a delete by id takes holds one row under such an id, a conflict on either side, and
    the residue check by id counts each for the key, under no other namespace's rows and
    no other id's. Without `by_id` none counts. Fails when a table's column or type does
    not bind, or when a table the purge deletes by id from is left out, so a key whose
    rows by id are left reads as purged whole."""
    # Every table a purge's delete binds the ids in, and the review records it deletes by
    # id (`decision_reviews.delete_by_memory_ids`).
    deleted = {
        (table, column)
        for table, where in (*store._DELETES, *store._AFTER_GRAPH)
        for column in re.findall(r"(\w*memory_id) IN \{ids:Array\(UUID\)\}", where)
    }
    assert set(store.BY_ID_TABLES) == deleted | {("loom.decision_reviews", "memory_id")}
    tables = sorted({table for table, _column in store.BY_ID_TABLES})
    ch = clickhouse_local.KeptCH(
        tmp_path,
        *(
            clickhouse_local.ddl(t.removeprefix("loom."))
            for t in (
                "loom.memory",
                "loom.memory_versions",
                "loom.entity_edge_rows",
                "loom.entity_triple_rows",
                *tables,
            )
        ),
    )
    left, other = str(uuid.uuid4()), str(uuid.uuid4())
    for table, column in store.BY_ID_TABLES:
        for memory_id, namespace in ((left, NS), (left, "other"), (other, NS)):
            row = {"org": ORG, "namespace": namespace, column: memory_id}
            if table == "loom.memory_record_conflicts":
                # Its sort key names no memory id: each conflict its own record.
                row["incoming_record_id"] = str(uuid.uuid4())
            await ch.insert(table, [row])
    ids = {KEY: {left}}
    got = await store.residue(ORG, NS, [KEY], ids, by_id=True, ch=ch)  # type: ignore[arg-type]
    assert got == {KEY: len(store.BY_ID_TABLES)}
    assert await store.residue(ORG, NS, [KEY], ids, ch=ch) == {}  # type: ignore[arg-type]


@needs_clickhouse
async def test_the_versions_under_the_other_name_a_plan_redacts_are_read_by_text(
    tmp_path: Path,
) -> None:
    """The versions of a decision under the shadow's name that state a text the plan takes
    or that of one of the memory versions it scrubs under the namespace's name, each with
    its hash: not those that state a text the plan keeps, those already redacted, those
    holding no real hash (a row written before hashes, beside a scrubbed version with
    none), those of another key or writer, or those stating the text of a version number
    the plan scrubs at another key. Fails when the scrubbed versions are read under the
    wrong name, key or writer, when a kept text or a redacted version is answered, or when
    a missing hash matches another."""
    ch = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("memory_versions"))
    taken, scrubbed, kept, unscrubbed, elsewhere = (
        "ab" * 32,
        "cd" * 32,
        "ef" * 32,
        "01" * 32,
        "23" * 32,
    )
    shadow = shadow_of(NS)

    def version(namespace: str, n: int, sha: str, **over: Any) -> dict[str, Any]:
        return _row(
            KEY, str(uuid.uuid4()), namespace=namespace, version=n, content_sha256=sha, **over
        )

    await ch.insert(
        "loom.memory_versions",
        [
            # The namespace's versions: 1 and 3 scrubbed, 3 with no hash, 2 not scrubbed,
            # and 4 scrubbed by number at another key.
            version(NS, 1, scrubbed),
            version(NS, 2, unscrubbed),
            version(NS, 3, ""),
            {**version(NS, 4, elsewhere), "memory_key": OTHER_KEY},
            # The shadow's versions.
            version(shadow, 10, scrubbed),
            version(shadow, 11, taken),
            version(shadow, 12, kept),
            version(shadow, 13, scrubbed, redacted_at="2026-06-02 00:00:00"),
            version(shadow, 14, ""),
            version(shadow, 15, unscrubbed),
            version(shadow, 16, elsewhere),
            {**version(shadow, 17, scrubbed), "memory_key": OTHER_KEY},
            {**version(shadow, 18, taken), "agent": "agent-z"},
        ],
    )
    key = (shadow, EXTRACTOR_AGENT, "-", "-", KEY)
    got = await store.versions_stating(
        ORG,
        key,
        [taken, kept],
        scrubbed=[1, 3, 4],
        scrubbed_in=NS,
        keeping=[kept],
        ch=ch,  # type: ignore[arg-type]
    )
    assert got == {10: scrubbed, 11: taken}
    # With nothing scrubbed the texts alone are read, and with neither nothing is.
    assert await store.versions_stating(ORG, key, [kept], ch=ch) == {12: kept}  # type: ignore[arg-type]
    assert await store.versions_stating(ORG, key, [], ch=ch) == {}  # type: ignore[arg-type]


@needs_clickhouse
async def test_a_delete_reads_what_the_decision_stated_from_what_only_its_purge_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a delete of a whole decision takes from the row a person keeps under the
    shadow's name (`decision_purge.stated_by_key`): each of its records under the
    namespace's name as a delete's first phase leaves them, superseded or tombstoned, as
    the statement hashes of both stage forms, none for a stripped record, and its memory
    versions there. Fails when the read needs the active record the tombstone closed, takes
    another key's or writer's records or versions, or counts a stripped record's empty
    statement."""
    ch = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("memory_records"),
        clickhouse_local.ddl("memory_record_fields"),
        clickhouse_local.ddl("memory_versions"),
    )
    monkeypatch.setattr(records, "_default_client", lambda: ch)

    def record(rid: int, outcome: str, **over: Any) -> dict[str, Any]:
        return {
            "record_id": f"00000000-0000-0000-0000-{rid:012d}",
            "org": ORG,
            "namespace": NS,
            "schema_name": SCHEMA_NAME,
            "memory_key": KEY,
            "identity_agent": EXTRACTOR_AGENT,
            "record_json": json.dumps({"outcome": outcome}),
            "status": "superseded",
            "version": 1,
            **over,
        }

    await ch.insert(
        "loom.memory_records",
        [
            record(1, "v1"),
            record(2, "v2", status="tombstoned", tombstoned_at="2026-06-02 00:00:00"),
            record(3, ""),  # stripped for its remaining sources to state again
            record(4, "v4", memory_key=OTHER_KEY),
            record(5, "v5", user_id="u-2"),
        ],
    )
    await ch.insert(
        "loom.memory_versions",
        [
            _row(KEY, str(uuid.uuid4()), version=1, content_sha256="ab" * 32),
            _row(KEY, str(uuid.uuid4()), version=2, content_sha256="cd" * 32),
            _row(OTHER_KEY, str(uuid.uuid4()), version=3, content_sha256="ef" * 32),
            _row(KEY, str(uuid.uuid4()), version=4, agent="agent-z"),
        ],
    )
    stated = await decision_purge.stated_by_key(ORG, (NS, EXTRACTOR_AGENT, "-", "-", KEY))

    def forms(outcome: str) -> frozenset[str]:
        return frozenset(
            sha256_value(memory_value({"outcome": outcome}, proposed=p)) for p in (False, True)
        )

    assert sorted(stated.statements, key=sorted) == sorted([forms("v1"), forms("v2")], key=sorted)
    assert stated.versions == [1, 2]
