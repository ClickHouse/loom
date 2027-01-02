"""A redaction is a graph write.

A graph read with `as_of` counts no link of a redacted version (`store.graph_support`),
so a redaction changes what a dated walk answers. It rewrites the version in place with
its hash kept: no insert reaches the observer that records a row that stopped holding.
The redaction records the write itself once the store's rewrite ended, raised or not, so
a walk `facts.traverse` remembered before it is read again, whatever the rest of the call
does.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import BackendTimeoutError
from server.memory import store as memory_repo
from server.memory.api.models_facts import FactsTraverseInput, FactsTraverseOutput
from server.memory.app import curation
from server.memory.app import facts as facts_handler
from server.memory.app import graph_write_marks as gwm
from server.memory.store import graph_projections as gp
from server.memory.store.history import HistoryTarget
from tests.unit.ch_fake import identity_answers_nothing

ORG, NS = "acme", "team"
MEMORY_ID = "11111111-1111-1111-1111-111111111111"
VERSION = 2


class _Marks:
    """The store of the graph-write marks as every process reads it, on its own clock."""

    def __init__(self) -> None:
        self.written: dict[tuple[str, str], datetime] = {}

    async def note_writes(self, keys: list[tuple[str, str]], **_: Any) -> None:
        for key in keys:
            self.written[key] = datetime.now(UTC)

    async def snapshot(self, org: str, namespace: str, **_: Any) -> gp.Snapshot:
        return gp.Snapshot(
            now=datetime.now(UTC),
            busy=frozenset(),
            written=self.written.get((org, namespace)),
            generation=None,
        )


@pytest.fixture
def marks(monkeypatch: pytest.MonkeyPatch) -> _Marks:
    identity_answers_nothing(monkeypatch)
    store = _Marks()
    monkeypatch.setattr(gp, "note_writes", store.note_writes)
    monkeypatch.setattr(gp, "snapshot", store.snapshot)
    facts_handler.reset_traverse_cache()
    return store


@pytest.fixture
def walks(monkeypatch: pytest.MonkeyPatch) -> list[FactsTraverseInput]:
    """The walks that read the graph: one a remembered walk answers reads nothing."""
    read: list[FactsTraverseInput] = []

    async def walk(
        input: FactsTraverseInput, *, follow: Any, rmap: Any, types: Any
    ) -> FactsTraverseOutput:
        read.append(input)
        return FactsTraverseOutput(seed=input.seed_entity, nodes=[])

    monkeypatch.setattr(facts_handler, "_handle_facts_traverse_uncached", walk)
    return read


async def _dated_walk() -> None:
    await facts_handler.handle_facts_traverse(
        FactsTraverseInput(
            org=ORG, namespace=NS, seed_entity="alice", as_of=datetime(2024, 6, 1, tzinfo=UTC)
        )
    )


def _target() -> HistoryTarget:
    """Version 2 of key `plan`, as `find_history_target` reads it."""
    return HistoryTarget.from_row(
        {
            "org": ORG,
            "memory_id": MEMORY_ID,
            "namespace": NS,
            "agent": "a",
            "user_id": "u1",
            "session_id": "-",
            "memory_key": "plan",
            "version": VERSION,
            "content_sha256": "h2",
            "memory_type": "semantic",
        }
    )


@pytest.fixture
def scrubbed(monkeypatch: pytest.MonkeyPatch, marks: _Marks) -> list[int]:
    """A redaction whose every store call answers that nothing is left to scrub, on a key
    with no live head; the versions the rewrite was asked for are kept. The rewrite finds
    no graph write noted or recorded yet: the write is noted once the rewrite ended, so
    that a walk read while it runs is read again after it."""
    import server.code.domain.index.repos as repos
    from server.core import authority_copy
    from server.memory.app import definition_review, link_suggestions, webhooks
    from server.memory.store import change_requests

    rewritten: list[int] = []

    def removal(op: str, **_: Any) -> Any:
        @asynccontextmanager
        async def held() -> AsyncIterator[list[str]]:
            yield []

        return held()

    async def rewrite(key: Any, memory_id: str, version: int, **_: Any) -> list[int]:
        assert (ORG, NS) not in gwm._unrecorded
        assert marks.written == {}
        rewritten.append(version)
        return []

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def no_rows(*_: Any, **__: Any) -> list[Any]:
        return []

    async def no_copies(*_: Any, **__: Any) -> tuple[bool, set[str]]:
        return False, set()

    async def none_deleted(*_: Any, **__: Any) -> int:
        return 0

    monkeypatch.setattr(curation.governance_journal, "removal", removal)
    monkeypatch.setattr(repos, "require_registry_read", lambda: None)
    monkeypatch.setattr(memory_repo, "live_heads_of_key", no_rows)
    monkeypatch.setattr(memory_repo, "profile_keys_built_from", no_rows)
    monkeypatch.setattr(memory_repo, "purge_derived_facts", none_deleted)
    monkeypatch.setattr(memory_repo, "redact_versions", rewrite)
    monkeypatch.setattr(memory_repo, "get_by_key_for_write", nothing)
    monkeypatch.setattr(memory_repo, "key_derivative_scrubs", no_rows)
    monkeypatch.setattr(memory_repo, "run_scrubs", nothing)
    monkeypatch.setattr(curation, "_scrub_shared_copies", no_copies)
    monkeypatch.setattr(definition_review, "redact_candidates", nothing)
    monkeypatch.setattr(link_suggestions, "scrub_redacted", nothing)
    monkeypatch.setattr(change_requests, "purge_keys", nothing)
    monkeypatch.setattr(memory_repo, "delete_llm_response_cache_by_key", none_deleted)
    monkeypatch.setattr(memory_repo, "delete_code_answers_by_key", none_deleted)
    monkeypatch.setattr(memory_repo, "delete_ask_precedents_by_key", none_deleted)
    monkeypatch.setattr(webhooks, "announce", nothing)
    monkeypatch.setattr(authority_copy, "marker", nothing)
    return rewritten


async def _redact() -> Any:
    return await curation.redact_version(
        ORG, _target(), VERSION, memory_id=MEMORY_ID, reason="pii", redacted_by="ops"
    )


async def test_a_redaction_drops_the_dated_walk_remembered_before_it(
    marks: _Marks, walks: list[FactsTraverseInput], scrubbed: list[int]
) -> None:
    """A redaction records a graph write, so the walk remembered before it is read
    again. The write is recorded for the namespace the version is stored under, in the
    store every process reads."""
    await _dated_walk()
    await _dated_walk()
    assert len(walks) == 1  # remembered

    out = await _redact()

    assert out.redacted and scrubbed == [VERSION]
    await _dated_walk()
    assert len(walks) == 2
    await gwm.flush_now()
    assert list(marks.written) == [(ORG, NS)]


async def test_a_redaction_that_fails_after_its_rewrite_drops_the_walk_too(
    marks: _Marks,
    walks: list[FactsTraverseInput],
    scrubbed: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The version is rewritten, then the read of the key's derived rows fails. The
    version is redacted all the same, so the write is recorded by a call that fails
    after its rewrite too, and the walk remembered before it is read again."""

    async def unread(*_: Any, **__: Any) -> list[Any]:
        raise ConnectionError("the derived rows were not read")

    monkeypatch.setattr(memory_repo, "key_derivative_scrubs", unread)
    await _dated_walk()

    with pytest.raises(ConnectionError):
        await _redact()

    assert scrubbed == [VERSION]
    await _dated_walk()
    assert len(walks) == 2
    await gwm.flush_now()
    assert list(marks.written) == [(ORG, NS)]


async def test_a_redaction_whose_rewrite_raises_drops_the_walk_too(
    marks: _Marks,
    walks: list[FactsTraverseInput],
    scrubbed: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The store takes the rewrite and then raises: a mutation ClickHouse registered
    still runs on the replicas after the wait for it ended in an error. The write is
    recorded by a rewrite that raised too, and the walk remembered before it is read
    again."""
    rewrite = memory_repo.redact_versions

    async def unconfirmed(*args: Any, **kwargs: Any) -> list[int]:
        await rewrite(*args, **kwargs)
        raise BackendTimeoutError(
            "a mutation of loom.memory_versions was not done on every replica",
            statement_class="ddl",
            timeout_s=300.0,
        )

    monkeypatch.setattr(memory_repo, "redact_versions", unconfirmed)
    await _dated_walk()

    with pytest.raises(BackendTimeoutError):
        await _redact()

    assert scrubbed == [VERSION]
    await _dated_walk()
    assert len(walks) == 2
    await gwm.flush_now()
    assert list(marks.written) == [(ORG, NS)]


async def test_a_refused_redaction_leaves_the_remembered_walk(
    marks: _Marks,
    walks: list[FactsTraverseInput],
    scrubbed: list[int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The version named is the key's live head, which a redaction refuses: it rewrites
    nothing, so it records no write and the walk stays remembered."""

    async def live_head(*_: Any, **__: Any) -> list[Any]:
        return [SimpleNamespace(namespace=NS, version=VERSION, redacted_at=None)]

    monkeypatch.setattr(memory_repo, "live_heads_of_key", live_head)
    await _dated_walk()

    out = await _redact()

    assert out.refused_head and scrubbed == []
    await _dated_walk()
    assert len(walks) == 1
    await gwm.flush_now()
    assert marks.written == {}
