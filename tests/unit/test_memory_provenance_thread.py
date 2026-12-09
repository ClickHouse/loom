"""memory.provenance offers a live transcript link, and its title, only for a conversation
that is still retained where the caller's read scope reads it: a deleted or erased
thread's tombstoned rows count for nothing. It names the kind of a source as
`memory.proposals` does: one classifier reads the trace for both."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.api.models_lifecycle import MemoryProvenanceInput
from server.memory.app import evidence_reads as evidence_reads
from server.memory.app import proposal_sources

_CANDIDATE = "0b7e4a52-6a39-4d0c-9c1e-3f1f5a8d2e11"
# One trace a row of the classifier's table, with the kind both ops answer for it.
_TRACES = {
    "": "manual",
    "conversation:t-1": "conversation",
    f"learning:{_CANDIDATE}": "learning",
    "run:r-1": "run",
    "contrast:s-bad<s-good": "contrast",
    "curated_doc://team/runbook.md#Deploys": "document",
    "extract:batch-4": "extracted",
    "pipeline:set_from_messages": "extracted",
    "observe.record": "observed",
    "consolidate.dense": "consolidated",
    "memory.consolidate": "consolidated",
    "profile.fold:preferences": "consolidated",
    "myapp://finding/detected": "app",
    "decision": "other",
}


class _CH:
    """Answers the thread read with the live threads alone, and every other read with
    nothing."""

    def __init__(self, live: tuple[str, ...] = ()) -> None:
        self.live = live
        self.sql: list[str] = []
        self.params: list[dict[str, Any]] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.sql.append(sql)
        if "FROM loom.conversation_threads" in sql:
            return {"title": "the chat"}
        return None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sql.append(sql)
        self.params.append(dict(params or {}))
        if "FROM loom.conversations" in sql:
            assert "tombstoned_at IS NULL" in sql
            return [{"thread_id": t} for t in params["tids"] if t in self.live]
        return []


@pytest.fixture
def provenance(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Runs memory.provenance for a row with `trace` on `ch` under `scope`."""

    async def read(ch: _CH, trace: str, scope: ReadFilters = WHOLE_NAMESPACE) -> Any:
        async def _row(*_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(source_trace=trace)

        monkeypatch.setattr("server.memory.store.get_by_key", _row)
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        monkeypatch.setattr("server.tasks.app.run.get_client", lambda: ch)
        monkeypatch.setattr("server.core.pg.enabled", lambda: False)
        monkeypatch.setattr(evidence_reads, "request_scope", lambda: scope)
        return await evidence_reads.handle_memory_provenance(
            MemoryProvenanceInput(org="o", namespace="n", agent="a", memory_key="k")
        )

    return read


async def test_an_erased_thread_is_not_live_and_withholds_its_title(provenance: Any) -> None:
    ch = _CH()
    out = await provenance(ch, "conversation:t-1")
    assert out.found and out.source_kind == "conversation" and out.thread_id == "t-1"
    assert out.thread_exists is False and out.thread_title == ""
    assert not any("FROM loom.conversation_threads" in sql for sql in ch.sql)

    out = await provenance(_CH(live=("t-1",)), "conversation:t-1")
    assert out.thread_exists is True and out.thread_title == "the chat"


async def test_a_thread_outside_the_callers_read_scope_is_not_live(provenance: Any) -> None:
    """Fails when the transcript link of a conversation is live for a token narrowed to
    one session, which no conversation row can be kept to, or when a token narrowed to
    one user reads the thread without its user."""
    session = ReadFilters(scope="own_session", user_id="u", session_id="s1")
    ch = _CH(live=("t-1",))
    out = await provenance(ch, "conversation:t-1", session)
    assert out.thread_exists is False and out.thread_title == ""
    assert not any("FROM loom.conversations" in sql for sql in ch.sql)

    user = ReadFilters(scope="own_user", user_id="u", session_id=None)
    ch = _CH(live=("t-1",))
    await provenance(ch, "conversation:t-1", user)
    [at] = [i for i, sql in enumerate(ch.sql) if "FROM loom.conversations" in sql]
    assert "user_id = {uid:String}" in ch.sql[at]
    assert {"org": "o", "ns": "n", "uid": "u"}.items() <= ch.params[at].items()


async def test_provenance_and_the_listing_answer_the_same_kind(provenance: Any) -> None:
    """Fails when `memory.provenance` or `memory.proposals` holds a mapping of its own
    from a trace to a kind: the two would name one source differently."""
    for trace, kind in _TRACES.items():
        ch = _CH()
        served = await provenance(ch, trace)
        [listed] = await proposal_sources.sources("o", "n", [("", trace)], WHOLE_NAMESPACE)
        assert (served.source_kind, listed.kind) == (kind, kind), trace
    labels = {
        "": "Added manually",
        "run:r-1": "From a run",
        "myapp://finding/detected": "myapp · finding/detected",
        "decision": "decision",
    }
    for trace, label in labels.items():
        assert (await provenance(_CH(), trace)).source_label == label
