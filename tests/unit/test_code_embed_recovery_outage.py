"""A provider that does not answer after the client's own retries is no stub's failure:
code embedding recovery leaves the stubs as they are, with no attempt spent, and sends no
other call that pass. Charging each stub an attempt, after a call per text, would mark
every one failed by the attempt cap, and recovery never fills a failed row once the
provider is back. A text the provider refuses is still charged to its row."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from server.code.workers import embed_recovery as w
from server.core.errors import ProviderUnavailableError
from server.llm import customer
from server.settings import settings
from tests.unit.test_code_embed_recovery_reuse import _Repo
from tests.unit.test_workers_poll_the_work import _chunk_stub, _FakeCodeRepo, _summary_stub


def _unavailable() -> ProviderUnavailableError:
    return ProviderUnavailableError(
        "the openai model m did not answer after its retries (HTTP 503)",
        provider="openai",
        model="m",
    )


class _Down:
    """Answers no call while `down`, and refuses any call holding a text in `refused`
    with a 400; otherwise embeds. Counts the calls per org."""

    model_name, dim = "fake-ngram-8", 8

    def __init__(self, refused: tuple[str, ...] = ()) -> None:
        self.down, self.refused = True, refused
        self.calls: dict[str, int] = {}

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        org = customer.current()
        self.calls[org] = self.calls.get(org, 0) + 1
        if any(t in self.refused for t in texts):
            raise RuntimeError("400 this text is refused")
        if self.down:
            raise _unavailable()
        return [[0.5] * self.dim for _ in texts]


def _stub(org: str, i: int) -> dict[str, Any]:
    return {"org": org, "namespace": "team-a", "context_text": f"def f{i}()", "embed_attempts": 0}


async def _embed(
    rows: list[dict[str, Any]], embedder: Any, result: w.CodeEmbedRecoveryResult
) -> _Repo:
    repo = _Repo()
    await w._embed_rows(
        repo,
        "code_chunks",
        rows,
        embedder,
        text_of=lambda r: str(r["context_text"]),
        max_attempts=settings.code_embed_max_attempts,
        result=result,
        refused=[],
    )
    return repo


def test_an_outage_spends_no_attempt_however_many_passes_it_lasts() -> None:
    """As many passes as a stub has attempts, one call each: the stubs stay as they are."""
    stubs = [_stub("acme", i) for i in range(3)]
    emb = _Down()
    for n in range(1, settings.code_embed_max_attempts + 1):
        result = w.CodeEmbedRecoveryResult()
        repo = asyncio.run(_embed([dict(s) for s in stubs], emb, result))
        assert repo.written == []  # no stub rewritten: no attempt, no failed stamp
        assert emb.calls == {"acme": n}
        assert result.provider_unavailable == 3
        assert result.failed == result.poisoned == 0


def test_an_outage_sends_no_other_call_of_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)  # two groups for acme
    rows = [_stub("acme", i) for i in range(4)] + [_stub("other", i) for i in range(2)]
    emb, result = _Down(), w.CodeEmbedRecoveryResult()
    repo = asyncio.run(_embed(rows, emb, result))
    assert emb.calls == {"acme": 1} and repo.written == []
    assert result.provider_unavailable == 6 and result.failed == 0


def test_the_outage_is_a_failed_leg_of_the_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.workers import pass_context

    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)

    async def run() -> pass_context.PassContext:
        with pass_context.ensure_pass("code_embed_recovery") as ctx:
            await _embed([_stub("acme", i) for i in range(4)], _Down(), w.CodeEmbedRecoveryResult())
            return ctx

    ctx = asyncio.run(run())
    assert ctx.count == 1
    assert ctx.first() == ("embed:acme", "ProviderUnavailableError", str(_unavailable()))


@pytest.mark.parametrize(
    ("refused", "calls"), [((), 1), (("def f1()",), 2)], ids=["batch", "isolating"]
)
def test_the_outage_is_no_texts_failure(refused: tuple[str, ...], calls: int) -> None:
    """Whether it ends the batch or a text sent alone once the batch failed, it raises."""
    emb = _Down(refused=refused)
    with pytest.raises(ProviderUnavailableError):
        asyncio.run(w._vectors_for(emb, ["def f0()", "def f1()"]))
    assert emb.calls == {"": calls}


def test_a_refused_text_is_still_its_rows_failure() -> None:
    emb = _Down(refused=("def f0()",))
    emb.down = False
    vectors, failures = asyncio.run(w._vectors_for(emb, ["def f0()", "def f1()"]))
    assert set(vectors) == {1} and failures == {0: "400 this text is refused"}


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeCodeRepo, _Down]:
    """Three namespaces' chunk and summary stubs above the watermarks, with no full scan
    due, and a provider that is down."""
    from server.code.domain.index import repos as repos_mod
    from server.code.store import index as code_index
    from server.embedding import embedder as emb_mod

    class _Cfg:
        def __init__(self, ns: str) -> None:
            self.org, self.namespace, self.embed_reuse_from = "o", ns, ""

    emb = _Down()
    repo = _FakeCodeRepo(
        {
            "code_chunks": [_chunk_stub(f"n{i}", i, 100 * i) for i in (1, 2, 3)],
            "code_summaries": [_summary_stub(f"n{i}", i, 100 * i) for i in (1, 2, 3)],
        }
    )
    monkeypatch.setattr(repos_mod, "configured_repos", lambda: [_Cfg(f"n{i}") for i in (1, 2, 3)])
    monkeypatch.setattr(emb_mod, "get_embedder", lambda: emb)
    monkeypatch.setattr(code_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(settings, "code_embed_recovery_full_scan_seconds", 1800)
    monkeypatch.setattr(w, "_watermark", {"code_chunks": 50, "code_summaries": 50})
    monkeypatch.setattr(w, "_full_scan_at", time.monotonic())
    monkeypatch.setattr(w, "_unpublished", set())
    monkeypatch.setattr(w, "_key_refused_since", {})
    return repo, emb


def test_the_stubs_an_outage_left_are_read_again_by_the_next_pass(
    scans: tuple[_FakeCodeRepo, _Down],
) -> None:
    """The scan's watermark would pass over the stubs the outage left, and only the next
    full scan would read them again. The pass's summaries send no call either."""
    repo, emb = scans
    result = asyncio.run(w.run_pass())
    assert result.provider_unavailable == 3 and result.rows_written == 0
    assert emb.calls == {"o": 1}
    assert not [c for c in repo.calls if c[1] == "code_summaries"]
    assert w._watermark == {"code_chunks": 50, "code_summaries": 50}
    emb.down = False
    result = asyncio.run(w.run_pass())
    assert (result.chunks_embedded, result.summaries_embedded) == (3, 3)
    assert w._watermark == {"code_chunks": 300, "code_summaries": 300}


def test_the_embed_phase_stops_on_an_outage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The stubs stay as they are, so without the stop the next page is the same one."""
    import argparse

    from server.cli import code_backfill

    pages: list[int] = []

    class _Pages(_Repo):
        async def pending_embed_chunks(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            pages.append(1)
            assert len(pages) < 3, "the backfill re-read the same page"
            return [{"org": "acme", "namespace": "team-a", "content": "def f(): pass"}]

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    recorded: list[dict[str, Any]] = []

    async def record(*_a: Any, **k: Any) -> None:
        recorded.append(k)

    monkeypatch.setattr("server.embedding.embedder.get_embedder", _Down)
    monkeypatch.setattr(code_backfill, "_record_manual_pass", record)
    monkeypatch.setattr(code_backfill, "_compact_after_bulk", nothing)
    monkeypatch.setattr(code_backfill, "connect_code_plane", nothing)
    monkeypatch.setattr(code_backfill, "_republish_counts", nothing)
    rc = asyncio.run(
        code_backfill._backfill_embed(_Pages(), "acme", "team-a", argparse.Namespace())
    )
    assert rc == 1 and pages == [1]
    assert "the embedding provider did not answer" in capsys.readouterr().err
    assert recorded[0]["errors"] == 1 and recorded[0]["counters"]["provider_unavailable"] == 1
