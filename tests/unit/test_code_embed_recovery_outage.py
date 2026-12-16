"""A call the provider does not answer after the client's own retries is no stub's failure:
code embedding recovery leaves the stub as it is, with no attempt spent. A text it does not
answer alone waits while its neighbours embed; an org whose calls it leaves unanswered
`OUTAGE_STOP` times in a row sends no other call that pass, and the table reads past its
stubs; a second org's call unanswered after that means the provider is down, and the pass
sends no other call. Charging each stub an attempt would mark every one failed by the
attempt cap, and recovery never fills a failed row once the provider is back. A text the
provider refuses is still charged to its row."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from server.code.workers import embed_recovery as w
from server.core.errors import ProviderUnavailableError
from server.llm import customer
from server.settings import settings
from server.workers.holds import OUTAGE_STOP, Outage
from tests.unit.test_code_embed_recovery_reuse import _Repo
from tests.unit.test_workers_poll_the_work import _chunk_stub, _FakeCodeRepo, _summary_stub


def _unavailable() -> ProviderUnavailableError:
    return ProviderUnavailableError(
        "the openai model m did not answer after its retries (HTTP 503)",
        provider="openai",
        model="m",
    )


class _Down:
    """Answers no call while `down`, nor a call of an org in `down_for` or holding a text in
    `unanswered`; refuses any call holding a text in `refused` with a 400; otherwise embeds.
    Counts the calls per org."""

    model_name, dim = "fake-ngram-8", 8

    def __init__(self, refused: tuple[str, ...] = (), unanswered: tuple[str, ...] = ()) -> None:
        self.down, self.down_for = True, set[str]()
        self.refused, self.unanswered = refused, unanswered
        self.calls: dict[str, int] = {}

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        org = customer.current()
        self.calls[org] = self.calls.get(org, 0) + 1
        if any(t in self.refused for t in texts):
            raise RuntimeError("400 this text is refused")
        if self.down or org in self.down_for or any(t in self.unanswered for t in texts):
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
    """As many passes as a stub has attempts, each sending the batch and `OUTAGE_STOP` of
    its texts alone: the stubs stay as they are."""
    stubs = [_stub("acme", i) for i in range(4)]
    emb = _Down()
    for n in range(1, settings.code_embed_max_attempts + 1):
        result = w.CodeEmbedRecoveryResult()
        repo = asyncio.run(_embed([dict(s) for s in stubs], emb, result))
        assert repo.written == []  # no stub rewritten: no attempt, no failed stamp
        assert emb.calls == {"acme": n * (1 + OUTAGE_STOP)}
        assert result.provider_unavailable == 4 and result.unanswered == {"acme"}
        assert result.failed == result.poisoned == 0


def test_a_text_not_answered_alone_is_left_and_its_neighbours_embed() -> None:
    """A server that answers one input with a 500 every time: the batch is isolated, and only
    that text's stub is left as it is."""
    emb = _Down(unanswered=("def f1()",))
    emb.down = False
    result = w.CodeEmbedRecoveryResult()
    repo = asyncio.run(_embed([_stub("acme", i) for i in range(3)], emb, result))
    assert [r["context_text"] for r in repo.written] == ["def f0()", "def f2()"]
    assert all(r["embedding_dim"] == 8 for r in repo.written)
    assert result.provider_unavailable == 1 and result.failed == 0
    assert result.unanswered == set()


def test_an_org_whose_calls_go_unanswered_is_set_aside_and_the_others_go_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One org's calls go unanswered (a gateway's 429 for its identity alone), another's
    answer: the first org's other calls are not sent, and the second org's stubs embed."""
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 3)  # two groups for acme
    emb = _Down()
    emb.down, emb.down_for = False, {"acme"}
    rows = [_stub("acme", i) for i in range(6)] + [_stub("globex", i) for i in range(2)]
    result = w.CodeEmbedRecoveryResult()
    repo = asyncio.run(_embed(rows, emb, result))
    assert emb.calls == {"acme": 1 + OUTAGE_STOP, "globex": 1}
    assert [(r["org"], r["embedding_dim"]) for r in repo.written] == [("globex", 8)] * 2
    assert result.unanswered == {"acme"} and not result.provider_down
    assert result.provider_unavailable == 6 and result.failed == 0


def test_a_second_org_unanswered_in_a_row_stops_the_pass() -> None:
    """The second org's calls count for themselves, and reach the stop too."""
    rows = [_stub(org, i) for org in ("acme", "globex", "initech") for i in range(3)]
    emb, result = _Down(), w.CodeEmbedRecoveryResult()
    repo = asyncio.run(_embed(rows, emb, result))
    assert emb.calls == {"acme": 1 + OUTAGE_STOP, "globex": 1 + OUTAGE_STOP}
    assert repo.written == []
    assert result.unanswered == {"acme", "globex"} and result.provider_down
    assert result.provider_unavailable == 9 and result.failed == 0


def test_a_second_org_whose_calls_span_groups_stops_the_pass_too() -> None:
    """The second org's unanswered calls are split between its namespaces: its second
    group reaches the stop, and the provider is down all the same."""
    second = [_stub("globex", i) for i in range(2)]
    second += [{**_stub("globex", i), "namespace": "team-b"} for i in range(2, 4)]
    rows = [_stub("acme", i) for i in range(3)] + second + [_stub("initech", i) for i in range(3)]
    emb, result = _Down(), w.CodeEmbedRecoveryResult()
    asyncio.run(_embed(rows, emb, result))
    assert emb.calls == {"acme": 1 + OUTAGE_STOP, "globex": 2 + OUTAGE_STOP}
    assert result.unanswered == {"acme", "globex"} and result.provider_down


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


def test_the_vectors_bought_before_the_provider_went_down_are_written() -> None:
    """The first text embeds alone, then `OUTAGE_STOP` texts in a row go unanswered: the
    vector is written, and the stubs not answered, the one never sent included, stay."""
    texts = tuple(f"def f{i}()" for i in range(1, 1 + OUTAGE_STOP))
    emb = _Down(unanswered=texts)
    emb.down = False
    result = w.CodeEmbedRecoveryResult()
    repo = asyncio.run(_embed([_stub("acme", i) for i in range(2 + OUTAGE_STOP)], emb, result))
    assert emb.calls == {"acme": 2 + OUTAGE_STOP}
    assert [(r["context_text"], r["embedding_dim"]) for r in repo.written] == [("def f0()", 8)]
    assert result.provider_unavailable == 1 + OUTAGE_STOP and result.unanswered == {"acme"}


def test_a_call_of_one_text_not_answered_is_sent_once() -> None:
    outage, emb = Outage(), _Down()
    assert asyncio.run(w._vectors_for(emb, ["def f0()"], outage)) == ({}, {})
    assert emb.calls == {"": 1} and outage.run == 1


def test_a_text_never_answered_after_another_orgs_outage_does_not_stand_for_the_provider() -> None:
    """One org's calls go unanswered, then another org's batch holds a text the provider
    answers with a 500 every time, first: that org's batch is sent per text, its other
    texts embed, and the pass goes on."""
    emb = _Down(unanswered=("def f0()",))
    emb.down, emb.down_for = False, {"acme"}
    rows = [_stub("acme", i) for i in range(3)] + [
        _stub(o, i) for o in ("globex", "initech") for i in range(3)
    ]
    result = w.CodeEmbedRecoveryResult()
    repo = asyncio.run(_embed(rows, emb, result))
    assert [(r["org"], r["context_text"]) for r in repo.written] == [
        (o, f"def f{i}()") for o in ("globex", "initech") for i in (1, 2)
    ]
    assert result.unanswered == {"acme"} and not result.provider_down


def test_a_refused_text_is_still_its_rows_failure() -> None:
    emb = _Down(refused=("def f0()",))
    emb.down = False
    vectors, failures = asyncio.run(w._vectors_for(emb, ["def f0()", "def f1()"], Outage()))
    assert set(vectors) == {1} and failures == {0: "400 this text is refused"}


class _Cfg:
    def __init__(self, org: str, ns: str) -> None:
        self.org, self.namespace, self.embed_reuse_from = org, ns, ""


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`run_pass` over a `_FakeCodeRepo` of the given stubs and configured repositories, with
    no full scan due, the watermarks at 50, and a provider that is down. Returns the repo and
    the embedder."""
    from server.code.domain.index import repos as repos_mod
    from server.code.store import index as code_index
    from server.embedding import embedder as emb_mod

    emb = _Down()

    def setup(
        stubs: dict[str, list[dict[str, Any]]], repos: list[tuple[str, str]]
    ) -> tuple[_FakeCodeRepo, _Down]:
        repo = _FakeCodeRepo(stubs)
        monkeypatch.setattr(repos_mod, "configured_repos", lambda: [_Cfg(*r) for r in repos])
        monkeypatch.setattr(code_index, "CodeRepo", lambda: repo)
        return repo, emb

    monkeypatch.setattr(emb_mod, "get_embedder", lambda: emb)
    monkeypatch.setattr(settings, "code_embed_recovery_full_scan_seconds", 1800)
    monkeypatch.setattr(w, "_watermark", {"code_chunks": 50, "code_summaries": 50})
    monkeypatch.setattr(w, "_full_scan_at", time.monotonic())
    monkeypatch.setattr(w, "_unpublished", set())
    monkeypatch.setattr(w, "_key_refused_since", {})
    return setup


def test_the_stubs_an_outage_left_are_read_again_once_the_provider_answers(scans: Any) -> None:
    """The scan's watermark would pass over the stubs the outage left, and only the next
    full scan would read them again. The org's summaries send no call either."""
    repo, emb = scans(
        {
            "code_chunks": [_chunk_stub(f"n{i}", i, 100 * i) for i in (1, 2, 3)],
            "code_summaries": [_summary_stub(f"n{i}", i, 100 * i) for i in (1, 2, 3)],
        },
        [("o", f"n{i}") for i in (1, 2, 3)],
    )
    result = asyncio.run(w.run_pass())
    assert result.provider_unavailable == 3 and result.rows_written == 0
    assert emb.calls == {"o": OUTAGE_STOP}
    assert not [c for c in repo.calls if c[:2] == ("rows", "code_summaries")]
    assert w._watermark == {"code_chunks": 50, "code_summaries": 50}
    emb.down = False
    result = asyncio.run(w.run_pass())
    assert (result.chunks_embedded, result.summaries_embedded) == (3, 3)
    assert w._watermark == {"code_chunks": 300, "code_summaries": 300}


def test_a_page_of_fewer_stubs_than_the_stop_is_read_again(scans: Any) -> None:
    """Two stubs cannot reach the stop, so the provider is not known to be down; with no
    answer after them, the next pass reads them again instead of the next full scan."""
    _repo, emb = scans(
        {"code_chunks": [_chunk_stub("n1", i, 100 * i) for i in (1, 2)]}, [("o", "n1")]
    )
    result = asyncio.run(w.run_pass())
    assert result.provider_unavailable == 2 and result.unanswered == set()
    assert w._watermark["code_chunks"] == 50
    emb.down = False
    assert asyncio.run(w.run_pass()).chunks_embedded == 2


def test_a_text_left_while_later_texts_answer_waits_for_the_full_scan(scans: Any) -> None:
    """The provider answered after the text it left: the page is not read again."""
    stubs = [{**_chunk_stub("n1", i, 100 * i), "context_text": f"def f{i}()"} for i in (1, 2, 3)]
    _repo, emb = scans({"code_chunks": stubs}, [("o", "n1")])
    emb.down, emb.unanswered = False, ("def f2()",)
    result = asyncio.run(w.run_pass())
    assert result.chunks_embedded == 2 and result.provider_unavailable == 1
    assert w._watermark["code_chunks"] == 300


def test_a_page_whose_last_text_is_never_answered_does_not_hold_back_the_next(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """The page's only live stub is a text the provider never answers, the rest superseded
    stub versions: the next page, whose texts the provider answers, is read in the same
    pass, and the watermark is not put back below them."""
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)  # one org: 2 keys a page
    left = {**_chunk_stub("n1", 1, 100), "context_text": "def f1()"}
    stale = _chunk_stub("n1", 2, 150)
    later = [_chunk_stub("n1", i, 100 * i) for i in (3, 4)]
    repo, emb = scans({"code_chunks": [left, stale, *later]}, [("o", "n1")])
    repo.embedded = {"code_chunks": [{**stale, "version": 160, "embedding_dim": 8}]}
    emb.down, emb.unanswered = False, ("def f1()",)
    result = asyncio.run(w.run_pass())
    assert result.chunks_embedded == 2 and result.provider_unavailable == 1
    assert w._watermark["code_chunks"] == 400


def test_a_chain_cut_short_after_a_text_left_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """The next page's chain of superseded stub versions is cut short with no live stub:
    the watermark stays past it, so the next pass reads on instead of the same chain."""
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)  # one org: 2 keys a page
    monkeypatch.setattr(w, "_MAX_SCANS_PER_TABLE", 1)
    left = {**_chunk_stub("n1", 1, 100), "context_text": "def f1()"}
    stale = [_chunk_stub("n1", i, v) for i, v in ((2, 150), (3, 200), (4, 250))]
    repo, emb = scans({"code_chunks": [left, *stale, _chunk_stub("n1", 5, 300)]}, [("o", "n1")])
    repo.embedded = {"code_chunks": [{**r, "version": 260, "embedding_dim": 8} for r in stale]}
    emb.down, emb.unanswered = False, ("def f1()",)
    result = asyncio.run(w.run_pass())
    assert result.provider_unavailable == 1 and w._watermark["code_chunks"] == 250
    assert asyncio.run(w.run_pass()).chunks_embedded == 1


def test_a_table_that_left_no_stub_keeps_its_watermark(scans: Any) -> None:
    """The chunks end on a text left unanswered; the summaries' page sends no call (its
    text is empty), so it left nothing, and its watermark is not put back."""
    chunk = {**_chunk_stub("n1", 1, 100), "context_text": "def f1()"}
    summary = {**_summary_stub("n1", 1, 200), "summary": ""}
    _repo, emb = scans({"code_chunks": [chunk], "code_summaries": [summary]}, [("o", "n1")])
    emb.down, emb.unanswered = False, ("def f1()",)
    result = asyncio.run(w.run_pass())
    assert result.provider_unavailable == 1 and result.failed == 1
    assert w._watermark == {"code_chunks": 50, "code_summaries": 200}


def test_the_watermark_goes_back_only_to_the_page_the_outage_left(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """The chain's first page held only superseded stub versions, so the next pass need not
    read it again: the watermark goes back to the floor of the page that held live stubs."""
    monkeypatch.setattr(settings, "code_embed_recovery_batch", OUTAGE_STOP)  # one org: a page
    stale = [_chunk_stub("n1", i, 100 + i) for i in range(OUTAGE_STOP)]
    live = [_chunk_stub("n1", i, 200 + i) for i in range(OUTAGE_STOP, 2 * OUTAGE_STOP)]
    repo, emb = scans({"code_chunks": stale + live}, [("o", "n1")])
    repo.embedded = {"code_chunks": [{**r, "version": 150, "embedding_dim": 8} for r in stale]}
    result = asyncio.run(w.run_pass())
    assert result.scans >= 2 and result.unanswered == {"o"}
    assert w._watermark["code_chunks"] == 100 + OUTAGE_STOP - 1


def test_a_table_the_provider_being_down_skips_keeps_its_scan_from_zero(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """A full-scan pass stops on the chunks: the next pass reads the summaries from version
    0, every org's, so a summary stub below their watermark is not left to the next full
    scan."""
    orgs = ["a"] * OUTAGE_STOP + ["b"] * OUTAGE_STOP  # a reaches the stop, then b
    chunks = [{**_chunk_stub("team-a", i, 100 * i), "org": o} for i, o in enumerate(orgs, 1)]
    summaries = [
        {**_summary_stub("team-a", i, v), "org": o} for i, o, v in ((1, "a", 40), (2, "c", 60))
    ]
    _repo, emb = scans(
        {"code_chunks": chunks, "code_summaries": summaries},
        [("a", "team-a"), ("b", "team-a"), ("c", "team-a")],
    )
    monkeypatch.setattr(w, "_full_scan_at", 0.0)  # this pass scans from version 0
    result = asyncio.run(w.run_pass())
    assert result.full_scan and result.provider_down and result.summaries_embedded == 0
    assert w._watermark["code_summaries"] == 0
    emb.down = False
    result = asyncio.run(w.run_pass())
    assert not result.full_scan and result.summaries_embedded == 2


def test_a_table_no_org_is_left_to_call_on_keeps_its_scan_from_zero(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """The only org is set aside on the chunks of a full-scan pass: the summaries send no
    call, and the next pass reads them from version 0."""
    chunks = [{**_chunk_stub("team-a", i, 100 * i), "org": "a"} for i in range(1, 1 + OUTAGE_STOP)]
    below = {**_summary_stub("team-a", 1, 40), "org": "a"}
    _repo, emb = scans({"code_chunks": chunks, "code_summaries": [below]}, [("a", "team-a")])
    monkeypatch.setattr(w, "_full_scan_at", 0.0)
    result = asyncio.run(w.run_pass())
    assert result.unanswered == {"a"} and not result.provider_down
    assert w._watermark == {"code_chunks": 0, "code_summaries": 0}
    emb.down = False
    result = asyncio.run(w.run_pass())
    assert (result.chunks_embedded, result.summaries_embedded) == (OUTAGE_STOP, 1)


def test_a_page_an_unanswered_org_fills_does_not_hold_back_the_others(
    monkeypatch: pytest.MonkeyPatch, scans: Any
) -> None:
    """One org's calls go unanswered and its stubs fill the page: the table reads the next
    page without them, and the other org's stubs embed in the same pass. The provider
    answered, so the outage was the org's own: the next pass is past the page, and the
    next full scan reads its stubs again."""
    monkeypatch.setattr(settings, "code_embed_recovery_batch", 2)  # 4 keys a page
    acme = [{**_chunk_stub("team-a", i, 100 * i), "org": "acme"} for i in range(1, 5)]
    globex = [{**_chunk_stub("team-a", i, 100 * i), "org": "globex"} for i in (5, 6)]
    repo, emb = scans({"code_chunks": acme + globex}, [("acme", "team-a"), ("globex", "team-a")])
    emb.down, emb.down_for = False, {"acme"}
    result = asyncio.run(w.run_pass())
    assert result.unanswered == {"acme"} and result.chunks_embedded == 2
    assert w._watermark["code_chunks"] == 600
    calls = dict(emb.calls)
    assert asyncio.run(w.run_pass()).keys_seen == 0 and emb.calls == calls
    emb.down_for, inserts = set(), len(repo.inserted)
    monkeypatch.setattr(w, "_full_scan_at", 0.0)
    asyncio.run(w.run_pass())
    written = [r for _table, rows in repo.inserted[inserts:] for r in rows if r["org"] == "acme"]
    assert len(written) == 4 and all(r["embedding_dim"] == 8 for r in written)


@pytest.mark.parametrize(
    ("stubs", "said"),
    [(1 + OUTAGE_STOP, "the embedding provider did not answer"), (1, "stalling on failures")],
    ids=["provider-down", "one-text"],
)
def test_the_embed_phase_stops_on_an_outage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stubs: int, said: str
) -> None:
    """The stubs stay as they are, so without the stop the next page is the same one."""
    import argparse

    from server.cli import code_backfill

    pages: list[int] = []

    class _Pages(_Repo):
        async def pending_embed_chunks(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:
            pages.append(1)
            assert len(pages) < 3, "the backfill re-read the same page"
            return [
                {"org": "acme", "namespace": "team-a", "content": f"def f{i}(): pass"}
                for i in range(stubs)
            ]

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
    assert said in capsys.readouterr().err
    assert (
        recorded[0]["errors"] == stubs and recorded[0]["counters"]["provider_unavailable"] == stubs
    )
