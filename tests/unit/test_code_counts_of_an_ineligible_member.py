"""A member waiting for the sweep to move it out of its store (an outside grant or a closed
join policy reached it) cannot read the store: the maintenance that publishes its counts and
coverage (`code_embed_recovery`, the ingest pass's post-steps) leaves them for after the
move, and reports no error for it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import server.code.app.index.ingest_pass as ingest_pass
from server.code.app.index import pass_budget as ingest_budget
from server.code.workers import embed_recovery
from server.core.errors import IndexingError

ORG, NS = "o", "code-w-b"


def _refused() -> IndexingError:
    return IndexingError("code-w-b is moving out of its store")


class _Refusing:
    """A repository whose member reads of the store are refused."""

    async def published_chunks_behind(self, *_a: Any) -> bool:
        raise _refused()

    async def pending_embed_chunks(self, *_a: Any, **_k: Any) -> list[Any]:
        raise _refused()

    async def refresh_table_counts(self, *_a: Any, **_k: Any) -> Any:
        raise _refused()

    async def refresh_coverage(self, *_a: Any, **_k: Any) -> Any:
        raise _refused()


async def test_embed_recovery_notes_no_error_for_a_member_that_cannot_read_its_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(embed_recovery, "_unpublished", {(ORG, NS)})
    result = embed_recovery.CodeEmbedRecoveryResult()
    await embed_recovery._note_behind(_Refusing(), {(ORG, NS)}, result)
    await embed_recovery._republish(
        _Refusing(), {(ORG, NS)}, SimpleNamespace(model_name="m"), 3, result, []
    )
    assert result.errors == []
    assert embed_recovery._unpublished == {(ORG, NS)}, "published once its move has ended"


async def test_the_ingest_post_steps_record_no_error_for_a_member_that_cannot_read_its_store() -> (
    None
):
    cfg = SimpleNamespace(org=ORG, namespace=NS, label=f"{ORG}/{NS}")
    plan = ingest_budget.RepoPass(cfg, _Refusing(), "h", "w", False, commits=1)
    result = ingest_budget.CodeIngestResult()
    await ingest_pass._post_steps(plan, result)
    assert result.errors == []
