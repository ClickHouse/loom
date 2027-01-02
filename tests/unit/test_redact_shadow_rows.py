"""`memory.redact` of a version stored in its target's derived shadow, on clickhouse-local
against the production tables: the call's governance record names the target, the
version's rows in `loom.memory` and `loom.memory_versions` are scrubbed in place under the
shadow, the key's search row of the redacted text goes, and every row of the target, and
the shadow's live head, stay as they were. The steps that read and write neither the
version tables nor the search rows are left out. Skips without the `clickhouse` binary."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, request_work
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryRedactInput, MemoryRedactOutput
from server.memory.app import curation, definition_review
from server.memory.store import change_requests
from server.memory.store.rows import build_first_version_row
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, TARGET, SHADOW = "acme", "c", "c~derived"
READ_SET = 7
WHO = {"agent": "a", "user_id": "u1", "session_id": "-"}
KEY = "plan"
PLAIN_ID = "11111111-1111-1111-1111-111111111111"
LABELLED_ID = "22222222-2222-2222-2222-222222222222"
SECRET = "the launch moves to the ninth"
CURRENT = "the launch date is not public"
# A definition key, whose private drafts a redaction of its text scrubs.
DEFINITION = {"agent": "-", "user_id": "-", "memory_key": "definition/launch"}
DRAFT_ID = "33333333-3333-3333-3333-333333333333"
_REDACT_CANDIDATES = definition_review.redact_candidates
# The store's delete of a key's change requests, which the fixture stubs.
_PURGE_REQUESTS = change_requests.purge_keys
_WRITTEN = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=2)
_SUPERSEDED_AT = _WRITTEN + timedelta(hours=1)
# The columns the scrub writes on the redacted version's rows, in both version tables.
_SCRUBBED = {
    "value",
    "value_json",
    "evidence",
    "entities",
    "concepts",
    "redacted_at",
    "redaction_reason",
}


@pytest.fixture
def bag() -> Iterator[request_work.RequestWork]:
    work = request_work.RequestWork()
    with request_work.bind(work):
        yield work


def _row(memory_id: str, namespace: str, version: int, text: str, **over: Any) -> dict[str, Any]:
    labelled = namespace == SHADOW
    return build_first_version_row(
        {
            "org": ORG,
            "namespace": namespace,
            **WHO,
            "memory_id": memory_id,
            "memory_key": KEY,
            "memory_type": "semantic",
            "value": json.dumps({"note": text}),
            "value_json": json.dumps({"note": text}),
            "content_sha256": sha256_value({"note": text}),
            "evidence": f"said: {text}",
            "entities": [text.split()[1]],
            "concepts": ["launch"],
            "confidence": 1.0,
            "version": version,
            "input_namespaces": ["r1#0"] if labelled else [],
            "label_set_id": READ_SET if labelled else 0,
            **over,
        },
        now=_WRITTEN,
    )


def _search_row(namespace: str, version: int, text: str, **over: Any) -> dict[str, Any]:
    columns: dict[str, Any] = {
        "org": ORG,
        "namespace": namespace,
        **WHO,
        "memory_key": KEY,
        "memory_type": "semantic",
        "content_excerpt": f"{json.dumps({'note': text})} (#{KEY})",
        "embedding_model": "fake-test",
        "embedding_dim": 3,
        "embedding": [0.1, 0.2, 0.3],
        "memory_key_embedding": [0.3, 0.2, 0.1],
        "memory_key_embedding_dim": 3,
        "content_sha256": sha256_value({"note": text}),
        "version": version,
        "last_reinforced_at": _WRITTEN,
        "label_set_id": READ_SET if namespace == SHADOW else 0,
    }
    return memory_repo.build_embedding_row(**{**columns, **over})


@pytest.fixture
def redacting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[KeptCH, list[dict[str, Any]], list[Any]]:
    """The version tables, the search rows and the derived facts on clickhouse-local, a
    caller whose scope of the target reads the shadow's `READ_SET` rows; the governance
    records and the announcements are kept."""
    import server.code.domain.index.repos as repos
    from server.core import authority_copy
    from server.memory.app import link_suggestions, webhooks
    from server.memory.store import change_requests, history, learnings, reads, redaction

    local = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_versions"),
        clickhouse_local.view("memory_versions_mv"),
        clickhouse_local.ddl_less_vector_codec("memory_embeddings"),
        ddl("memory_chunks"),
        ddl("memory_code_links"),
        ddl("memory_vector_state"),
        ddl("learnings_queue"),
        ddl("derived_facts"),
    )
    for module in (history, learnings, reads, redaction):
        monkeypatch.setattr(module, "_default_client", lambda: local)
    monkeypatch.setattr("server.core.ch.get_client", lambda: local)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if targets == (TARGET,):
            return LabelScope(targets=targets, shadows={SHADOW: (READ_SET,)})
        return LabelScope(targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    records: list[dict[str, Any]] = []

    def removal(op: str, **kw: Any) -> Any:
        @asynccontextmanager
        async def held() -> AsyncIterator[list[str]]:
            records.append({"op": op, **kw})
            yield []

        return held()

    announced: list[Any] = []

    async def announce(changes: list[Any]) -> bool:
        announced.extend(changes)
        return True

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def no_copies(*_: Any, **__: Any) -> tuple[bool, set[str]]:
        return False, set()

    async def none_deleted(*_: Any, **__: Any) -> int:
        return 0

    async def no_links(*_: Any) -> str:
        return ""

    monkeypatch.setattr(curation.governance_journal, "removal", removal)
    monkeypatch.setattr(curation, "gate_row", nothing)
    monkeypatch.setattr(curation, "_live_link_inputs", no_links)
    monkeypatch.setattr(curation, "_scrub_shared_copies", no_copies)
    monkeypatch.setattr(webhooks, "announce", announce)
    monkeypatch.setattr(definition_review, "redact_candidates", nothing)
    monkeypatch.setattr(link_suggestions, "scrub_redacted", nothing)
    monkeypatch.setattr(change_requests, "purge_keys", nothing)
    monkeypatch.setattr(memory_repo, "delete_llm_response_cache_by_key", none_deleted)
    monkeypatch.setattr(memory_repo, "delete_code_answers_by_key", none_deleted)
    monkeypatch.setattr(memory_repo, "delete_ask_precedents_by_key", none_deleted)
    monkeypatch.setattr(authority_copy, "marker", nothing)
    monkeypatch.setattr(repos, "require_registry_read", lambda: None)
    return local, records, announced


async def _seed(ch: KeptCH) -> None:
    """The key's plain version 50 in the target, superseded at 60 when a labelled write
    stored version 100 in the shadow; version 200 is the shadow's live head. Each write
    left its search row."""
    for row in (
        _row(PLAIN_ID, TARGET, 50, "the launch is on the first"),
        _row(
            PLAIN_ID,
            TARGET,
            60,
            "the launch is on the first",
            tombstoned_at=_SUPERSEDED_AT,
            source_trace="superseded:label",
        ),
        _row(LABELLED_ID, SHADOW, 100, SECRET),
        _row(LABELLED_ID, SHADOW, 200, CURRENT),
    ):
        await ch.insert("loom.memory", [row])
    for search in (
        _search_row(TARGET, 50, "the launch is on the first"),
        _search_row(TARGET, 60, "the launch is on the first", tombstoned_at=_SUPERSEDED_AT),
        _search_row(SHADOW, 100, SECRET),
        _search_row(SHADOW, 200, CURRENT),
    ):
        await ch.insert("loom.memory_embeddings", [search])


async def _rows(ch: KeptCH, table: str) -> list[dict[str, Any]]:
    """Every stored row of the key in `table`, unmerged, by name and version."""
    return await ch.query_all(
        f"SELECT * FROM {table} WHERE memory_key = {{k:String}} ORDER BY namespace, version",
        {"k": KEY},
    )


async def _draft(ch: KeptCH, monkeypatch: pytest.MonkeyPatch) -> None:
    """A private draft of `SECRET` filed under the target, and the redaction's real draft
    scrub, with the draft's review claim and the writer fence granted."""
    from server.core import lease_writes, leases

    @asynccontextmanager
    async def claimed(*_a: Any, **_k: Any) -> AsyncIterator[bool]:
        yield True

    @asynccontextmanager
    async def fenced(*_a: Any, **_k: Any) -> AsyncIterator[Any]:
        yield lambda _uncertain: None

    monkeypatch.setattr(definition_review, "redact_candidates", _REDACT_CANDIDATES)
    monkeypatch.setattr(leases, "holding", claimed)
    monkeypatch.setattr(lease_writes, "fenced", fenced)
    await ch.insert(
        "loom.learnings_queue",
        [
            {
                "candidate_id": DRAFT_ID,
                "org": ORG,
                "namespace": TARGET,
                "memory_key": DEFINITION["memory_key"],
                "memory_type": "semantic",
                "proposed_value": json.dumps({"note": SECRET}),
                "supporter_count": 1,
                "confidence_avg": 1.0,
                "supporters": [],
                "status": "pending",
                "version": 1,
                "source_kind": "knowledge_gap",
            }
        ],
    )


async def _drafted(ch: KeptCH) -> str:
    """The draft's proposed value as stored now."""
    [row] = await ch.query_all(
        "SELECT proposed_value FROM loom.learnings_queue FINAL WHERE candidate_id = {c:UUID}",
        {"c": DRAFT_ID},
    )
    return str(row["proposed_value"])


def _changed(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    assert set(before) == set(after)
    return {c for c in after if after[c] != before[c]}


@pytest.mark.usefixtures("bag")
async def test_a_shadow_versions_rows_are_scrubbed_under_the_shadow_and_recorded_under_the_target(
    redacting: tuple[KeptCH, list[dict[str, Any]], list[Any]],
) -> None:
    """Fails when the governance record names the shadow, where no reader of the target's
    records finds it, or when the scrub reaches a row of the target or the shadow's live
    head."""
    ch, records, announced = redacting
    await _seed(ch)
    memory_before = await _rows(ch, "loom.memory")
    versions_before = await _rows(ch, "loom.memory_versions")
    search_before = await _rows(ch, "loom.memory_embeddings")

    out = await curation.handle_memory_redact(
        MemoryRedactInput(org=ORG, memory_id=LABELLED_ID, version=100, reason="pii")
    )

    assert out == MemoryRedactOutput(redacted=True, redacted_at=out.redacted_at)
    assert out.redacted_at is not None
    assert records == [
        {
            "op": "memory.redact",
            "org": ORG,
            "namespace": TARGET,
            "body": {"ids": [LABELLED_ID], "version": 100},
            "actor": "",  # no token: auth is off
            **WHO,
        }
    ]
    for table, before in (
        ("loom.memory", memory_before),
        ("loom.memory_versions", versions_before),
    ):
        after = await _rows(ch, table)
        assert [(r["namespace"], int(r["version"])) for r in after] == [
            (TARGET, 50),
            (TARGET, 60),
            (SHADOW, 100),
            (SHADOW, 200),
        ]
        # The target's rows and the shadow's live head are as they were.
        assert [after[i] for i in (0, 1, 3)] == [before[i] for i in (0, 1, 3)]
        redacted = after[2]
        assert _changed(before[2], redacted) == _SCRUBBED, table
        assert (redacted["value"], redacted["value_json"], redacted["evidence"]) == (
            '"[REDACTED]"',
            {},
            "",
        )
        assert (redacted["entities"], redacted["concepts"]) == ([], [])
        assert redacted["redaction_reason"] == "pii|"
        # Stored to the second.
        assert redacted["redacted_at"] == out.redacted_at.replace(microsecond=0)
    # The search row of the redacted text goes; the target's and the live head's stay.
    search = await _rows(ch, "loom.memory_embeddings")
    assert search == [search_before[i] for i in (0, 1, 3)]
    assert [(event, change["namespace"], change["version"]) for event, change in announced] == [
        ("memory.redacted", SHADOW, 100)
    ]


@pytest.mark.parametrize("keep", [False, True], ids=["purged", "kept"])
async def test_a_redaction_told_to_keep_the_change_requests_leaves_them(
    redacting: tuple[KeptCH, list[dict[str, Any]], list[Any]],
    monkeypatch: pytest.MonkeyPatch,
    keep: bool,
) -> None:
    """A change request filed on the key under each of its names and one on another key,
    in `loom.memory_change_requests` on clickhouse-local, read back after the redaction.
    Fails when a redaction leaves a request on the key, under either name, or takes the
    other key's, or when one told to keep them (`keep_requests`: a decision move's
    redaction of a kept row's history, whose purge carries each one the target lacks and
    then deletes them) deletes any."""
    from server.memory.store import history

    ch, _records, _announced = redacting
    await _seed(ch)
    ch.create(ddl("memory_change_requests"))
    monkeypatch.setattr(change_requests, "purge_keys", _PURGE_REQUESTS)
    monkeypatch.setattr(change_requests, "_default_client", lambda: ch)
    other = (TARGET, "other", "asked about another key")
    # In the order the read sorts them.
    filed = [
        other,
        (TARGET, KEY, "asked under the target"),
        (SHADOW, KEY, "asked under the shadow"),
    ]
    for namespace, key, requester in filed:
        await ch.insert(
            "loom.memory_change_requests",
            [
                {
                    "org": ORG,
                    "namespace": namespace,
                    **WHO,
                    "memory_id": LABELLED_ID,
                    "memory_key": key,
                    "fingerprint": sha256_value(requester),
                    "requester": requester,
                    "action": "update",
                    "asked_at": _WRITTEN,
                    "version": 1,
                }
            ],
        )
    target = await history.find_history_target(ORG, LABELLED_ID, 100)
    assert target is not None
    out = await curation.redact_version(
        ORG,
        target,
        100,
        memory_id=LABELLED_ID,
        reason="pii",
        redacted_by="",
        gated=False,
        keep_requests=keep,
    )
    assert out.redacted
    left = await ch.query_all(
        "SELECT namespace, memory_key, requester FROM loom.memory_change_requests"
        " ORDER BY namespace, memory_key, requester"
    )
    held = [(r["namespace"], r["memory_key"], r["requester"]) for r in left]
    assert held == (filed if keep else [other])


REMOVED = "gone#0"


@pytest.mark.usefixtures("bag")
async def test_a_target_version_a_removal_hides_is_scrubbed_with_no_announcement(
    redacting: tuple[KeptCH, list[dict[str, Any]], list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Version 50 of the target carries a removal the caller does not hold; version 60 is
    the key's live head. Fails when the scrub announces the version to the target's
    webhooks, as `memory.delete` announces no version it does not serve: a receiver then
    learns of a version the caller may not read. The version is scrubbed, its record names
    it under the target, and the answer is a missing version's."""
    ch, records, announced = redacting

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={TARGET: (REMOVED,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    await ch.insert(
        "loom.memory",
        [_row(PLAIN_ID, TARGET, 50, SECRET, reach_removed=[REMOVED])],
    )
    await ch.insert("loom.memory", [_row(PLAIN_ID, TARGET, 60, CURRENT)])
    await ch.insert("loom.memory_embeddings", [_search_row(TARGET, 60, CURRENT)])
    versions_before = await _rows(ch, "loom.memory_versions")
    search_before = await _rows(ch, "loom.memory_embeddings")

    out = await curation.handle_memory_redact(
        MemoryRedactInput(org=ORG, memory_id=PLAIN_ID, version=50, reason="pii")
    )

    assert out == MemoryRedactOutput(redacted=False)
    assert announced == []
    assert records == [
        {
            "op": "memory.redact",
            "org": ORG,
            "namespace": TARGET,
            "body": {"ids": [PLAIN_ID], "version": 50},
            "actor": "",
            **WHO,
        }
    ]
    after = await _rows(ch, "loom.memory_versions")
    assert [int(r["version"]) for r in after] == [50, 60]
    assert after[1] == versions_before[1]
    assert _changed(versions_before[0], after[0]) == _SCRUBBED
    assert (after[0]["value"], after[0]["redaction_reason"]) == ('"[REDACTED]"', "pii|")
    assert await _rows(ch, "loom.memory_embeddings") == search_before


@pytest.mark.usefixtures("bag")
async def test_the_drafts_of_a_text_the_target_still_serves_are_spared(
    redacting: tuple[KeptCH, list[dict[str, Any]], list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shadow's version 100 is redacted; its text is the target's live head at 300,
    which a write that was not served version 100 stored, superseding the shadow at 200.
    Drafts are read under the target, so they are judged by the head that still serves
    the text. Fails when they are judged by the shadow's head alone (none), which blanks
    the draft of a text the key still serves."""
    ch, _, _ = redacting
    await _draft(ch, monkeypatch)
    for row in (
        _row(LABELLED_ID, SHADOW, 100, SECRET, **DEFINITION),
        _row(
            LABELLED_ID,
            SHADOW,
            200,
            SECRET,
            tombstoned_at=_SUPERSEDED_AT,
            source_trace="superseded:label",
            **DEFINITION,
        ),
        _row(PLAIN_ID, TARGET, 300, SECRET, **DEFINITION),
    ):
        await ch.insert("loom.memory", [row])

    out = await curation.handle_memory_redact(
        MemoryRedactInput(org=ORG, memory_id=LABELLED_ID, version=100, reason="pii")
    )

    assert out.redacted is True
    assert await _drafted(ch) == json.dumps({"note": SECRET})


@pytest.mark.parametrize("hidden_head", [False, True], ids=["no_shadow_head", "hidden_head"])
@pytest.mark.usefixtures("bag")
async def test_a_shadow_head_the_caller_is_not_served_spares_no_draft(
    redacting: tuple[KeptCH, list[dict[str, Any]], list[Any]],
    monkeypatch: pytest.MonkeyPatch,
    hidden_head: bool,
) -> None:
    """An admin redacts the target's version 50, which they read; the target's version 60,
    a copy of its text, deleted the key and is scrubbed with it. With `hidden_head`, the
    key's live head is version 100 in the shadow, with the same text, under a label the
    admin does not read. Fails when that head spares the target's draft of the text:
    listing the drafts afterwards would tell the admin that a version they are not served
    still holds the text. The draft is blanked, and the answer given, as with no such
    head."""
    ch, _, announced = redacting
    await _draft(ch, monkeypatch)
    rows = [
        _row(PLAIN_ID, TARGET, 50, SECRET, **DEFINITION),
        _row(PLAIN_ID, TARGET, 60, SECRET, tombstoned_at=_SUPERSEDED_AT, **DEFINITION),
    ]
    if hidden_head:
        rows.append(_row(LABELLED_ID, SHADOW, 100, SECRET, label_set_id=READ_SET + 1, **DEFINITION))
    for row in rows:
        await ch.insert("loom.memory", [row])

    out = await curation.handle_memory_redact(
        MemoryRedactInput(org=ORG, memory_id=PLAIN_ID, version=50, reason="pii")
    )

    assert out == MemoryRedactOutput(redacted=True, redacted_at=out.redacted_at)
    assert await _drafted(ch) == ""
    assert [(event, change["namespace"], change["version"]) for event, change in announced] == [
        ("memory.redacted", TARGET, 50),
        ("memory.redacted", TARGET, 60),
    ]
