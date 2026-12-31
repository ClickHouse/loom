"""A repository is ready when it is searchable.

The bootstrap embeds inline when a real provider is up, the last slice
writes `embedding` until the vector leg covers the threshold, every surface
carries the coverage, code.search says "lexical only" below it, and the
stage detail carries an ETA while indexing.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import bootstrap as bs
from server.code.app.index import edge_pass
from server.code.domain.extract.bounded_parse import LockGaveUp, ParseTimeout, not_ran
from server.core.ch import sequential_reads_active
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.code_fixtures import repo_config
from tests.unit.code_paths_kit import serve_state

ORG, NS = "o", "code-widgets"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    bs.reset_embed_breaker()
    monkeypatch.setattr(settings, "code_ready_embed_coverage", 0.95)
    yield
    bs.reset_embed_breaker()


# ---- coverage math and the threshold ---------------------------------------


def test_coverage_is_embedded_over_embeddable_and_full_when_nothing_waits() -> None:
    assert bs.embedding_coverage(0, 0) == 1.0
    assert bs.embedding_coverage(100, 41) == pytest.approx(0.41)
    assert bs.embedding_coverage(10, 12) == 1.0  # clamped, never > 1
    assert bs.embedding_coverage(10, -1) == 0.0


def test_ready_threshold_is_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    assert bs.is_searchable(0.95) and bs.is_searchable(1.0)
    assert not bs.is_searchable(0.949)
    monkeypatch.setattr(settings, "code_ready_embed_coverage", 0.5)
    assert bs.is_searchable(0.5) and not bs.is_searchable(0.41)


# ---- ETA ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("remaining", "rate", "expected"),
    [
        (1000, 0.0, ""),  # no rate: nothing to divide by
        (0, 7.0, ""),  # nothing left
        (38 * 60 * 7, 7.0, "~38 min left"),
        (5, 7.0, "~1 min left"),  # never "0 min"
        (2 * 3600 * 7, 7.0, "~2 h left"),
        ((2 * 3600 + 30 * 60) * 7, 7.0, "~2 h 30 min left"),
    ],
)
def test_eta_text(remaining: int, rate: float, expected: str) -> None:
    assert bs.eta_text(remaining, rate) == expected


# ---- which embedder a slice uses --------------------------------------------


class _Real:
    model_name = "text-embedding-3-small"

    async def embed(self, text: str) -> list[float]:
        return [1.0]


def test_bootstrap_embedder_is_none_for_the_fake_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.embedding import embedder as emb
    from server.embedding.fake import FakeNGramEmbedder

    monkeypatch.setattr(emb, "get_embedder", lambda: FakeNGramEmbedder(dim=8))
    assert bs.bootstrap_embedder() is None


def test_bootstrap_embedder_is_the_real_one_unless_the_breaker_is_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.embedding import embedder as emb

    real = _Real()
    monkeypatch.setattr(emb, "get_embedder", lambda: real)
    assert bs.bootstrap_embedder() is real
    bs.open_embed_breaker()
    assert bs.bootstrap_embedder() is None
    bs.reset_embed_breaker()
    assert bs.bootstrap_embedder() is real


def test_breaker_closes_by_itself_after_the_hold() -> None:
    bs.open_embed_breaker(now=1000.0)
    assert bs.embed_breaker_open(now=1000.0 + settings.code_bootstrap_embed_breaker_hold_s - 1)
    assert not bs.embed_breaker_open(now=1000.0 + settings.code_bootstrap_embed_breaker_hold_s)


# ---- index_slice end to end over fakes ---------------------------------------


class _Repo:
    def __init__(self, embeddable: int = 0, embedded: int = 0) -> None:
        self.state: dict[str, str] = {}
        # a pin a test writes is this build's, of the entry's prefixes
        self.details = {bs.HEAD_KEY: bs.pin_selection(_cfg())}
        self.cov = (embeddable, embedded)
        self.stages: list[tuple[str, dict[str, Any]]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
        return {key: self.state.get(key, "") for key in keys}

    async def state_entries(
        self, pairs: list[tuple[str, str]], key: str
    ) -> dict[tuple[str, str], dict[str, str]]:
        if key not in self.state:
            return {}
        return dict.fromkeys(pairs, {"value": self.state[key], "detail": self.details[key]})

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.state[key], self.details[key] = value, detail
        if key == bs.STAGE_KEY:
            self.stages.append((value, json.loads(detail) if detail else {}))

    async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
        return self.cov

    async def live_paths_for_lang(self, org: str, ns: str, lang: str) -> list[str]:
        return []

    async def newest_edge_version(self, org: str, ns: str) -> int:
        return 0


def _cfg() -> Any:
    return repo_config(
        org=ORG,
        namespace=NS,
        git_dir="/nowhere.git",
        path_prefixes=(),
    )


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    paths: list[str],
    embedder: Any,
    *,
    provider_answers: bool = True,
) -> list[dict[str, Any]]:
    """Fake the git reads, the denylist, ingest_file (recording its kwargs)
    and the stamps; `provider_answers=False` makes every chunk a stub."""
    from server.code.app.index import denylist as dl
    from server.code.app.index import gitrepo, ingest_headers
    from server.code.app.index import ingest as ing
    from server.embedding import embedder as emb

    calls: list[dict[str, Any]] = []

    async def ls_tree(git_dir: str, head: str, prefixes: Any) -> list[str]:
        return list(paths)

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> bytes:
        return b"int x;"

    async def load_denylist(cfg: Any, head: str, show: Any) -> None:
        return None

    async def ingest_file(repo: Any, org: str, ns: str, **kw: Any) -> Any:
        calls.append(kw)
        embedded = 1 if kw.get("embedder") is not None and provider_answers else 0
        return SimpleNamespace(embedded=embedded, embed_stubs=1 - embedded, error="")

    async def stamps(repo: Any, org: str, ns: str) -> None:
        repo.state["stamps"] = "recorded"

    monkeypatch.setattr(gitrepo, "ls_tree", ls_tree)
    monkeypatch.setattr(gitrepo, "show_file", show_file)
    monkeypatch.setattr(dl, "load_denylist", load_denylist)
    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    monkeypatch.setattr(ingest_headers, "headers_first", lambda ps: list(ps))
    monkeypatch.setattr(emb, "get_embedder", lambda: embedder)
    monkeypatch.setattr(bs, "record_backfill_stamps", stamps)
    return calls


def test_a_slice_embeds_with_the_real_provider_and_writes_the_eta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = _Real()
    calls = _wire(monkeypatch, ["a.cpp", "b.cpp", "c.cpp"], real)
    repo = _Repo()
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, max_files=2))
    assert progress == {"done": 2, "total": 3, "stage": "indexing"}
    assert len(calls) == 2 and all(c["embedder"] is real for c in calls)
    assert all(c["embedding_model"] == real.model_name for c in calls)
    stage, detail = repo.stages[-1]
    assert stage == "indexing"
    assert detail["done"] == 2 and detail["total"] == 3 and detail["embedded"] == 2
    assert detail["eta"] == "~1 min left"  # 1 file left at an instant rate
    assert repo.state[bs.CURSOR_KEY] == "2"
    assert not bs.embed_breaker_open()  # the provider answered


def test_a_slice_stores_stubs_for_the_fake_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.embedding.fake import FakeNGramEmbedder

    calls = _wire(monkeypatch, ["a.cpp", "b.cpp"], FakeNGramEmbedder(dim=8))
    asyncio.run(bs.index_slice(_cfg(), _Repo(), "f" * 40, max_files=1))
    assert calls and all(c["embedder"] is None for c in calls)


def _passes(calls: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """The paths indexed and the paths whose edges alone were resolved, in order."""
    edges = [c["path"] for c in calls if c.get("edges_only")]
    return [c["path"] for c in calls if not c.get("edges_only")], edges


def test_the_edge_pass_runs_in_slices_before_the_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ["a.cpp", "b.cpp", "c.cpp"]
    calls = _wire(monkeypatch, paths, _Real())
    repo = _Repo()

    async def step() -> dict[str, Any]:
        return await bs.index_slice(_cfg(), repo, "f" * 40, max_files=2)

    asyncio.run(step())
    assert repo.state[edge_pass.EDGES_OWED_KEY] == "first-index"
    # The last file is indexed; the pass's remaining file goes to the edge pass.
    progress = asyncio.run(step())
    assert progress == {
        "done": 3,
        "total": 3,
        "stage": "indexing",
        "edges_done": 1,
        "edges_resolved": 1,
    }
    assert _passes(calls) == (paths, ["a.cpp"])
    detail = {"done": 3, "total": 3, "edges_done": 1, "errors": 0}
    assert repo.stages[-1] == ("indexing", detail)
    assert "git_head" not in repo.state
    # A CLI run that resumes here reads the pass as owed and the index as done.
    assert repo.state[bs.CURSOR_KEY] == "3"
    assert repo.state[edge_pass.EDGES_OWED_KEY].startswith("first-index:1:")
    progress = asyncio.run(step())
    assert progress["stage"] == "ready"
    assert _passes(calls) == (paths, paths)
    assert repo.state["git_head"] == "f" * 40
    assert repo.state[bs.CURSOR_KEY] == repo.state[edge_pass.EDGES_OWED_KEY] == ""


def test_the_edge_pass_resolves_against_the_name_table_with_sequential_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slice's index phase inserted the last symbols a moment ago: a lookup on a
    replica that has yet to receive them binds nothing, and the entry would be published
    ready with those calls unbound. A file tried again reads the same way."""
    from server.code.app.index import ingest as ing

    _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    resolved: list[tuple[str, bool]] = []

    async def ingest_file(repo: Any, org: str, ns: str, **kw: Any) -> Any:
        if kw.get("edges_only"):
            resolved.append((kw["path"], sequential_reads_active()))
            if resolved == [("a.cpp", True), ("b.cpp", True)]:
                raise TimeoutError("name table read timed out")  # tried once more
        return SimpleNamespace(embedded=0, embed_stubs=0, error="")

    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    progress = asyncio.run(bs.index_slice(_cfg(), _Repo(), "f" * 40, max_files=4))
    assert progress["stage"] == "ready"
    assert resolved == [("a.cpp", True), ("b.cpp", True), ("b.cpp", True)]


def test_an_edge_slice_neither_picks_a_reuse_source_nor_an_embedder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The edge pass embeds nothing: its slices spend none of the budget on the search
    for a sibling to reuse vectors from."""

    async def reuse_source(*_a: Any, **_k: Any) -> str:
        raise AssertionError("an edge slice looked for a reuse source")

    _wire(monkeypatch, ["a.cpp"], _Real())
    monkeypatch.setattr(bs, "reuse_source", reuse_source)
    monkeypatch.setattr(bs, "bootstrap_embedder", lambda: pytest.fail("embedder picked"))
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "1"
    assert asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))["stage"] == "ready"


def test_an_edge_pass_past_the_budget_is_partial_and_starts_no_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _wire(monkeypatch, ["a.cpp"], _Real())
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "1"
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, stop_after=0.0))
    assert progress["stage"] == "indexing" and progress["partial"] is True
    assert calls == [] and "git_head" not in repo.state


def test_files_indexed_after_the_edge_pass_began_start_it_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new file can define what a resolved one uses."""
    calls = _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    repo = _Repo()
    repo.state |= {bs.CURSOR_KEY: "1", edge_pass.EDGES_OWED_KEY: "first-index:1:5:0:0:"}
    asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert _passes(calls) == (["b.cpp"], ["a.cpp", "b.cpp"])


def test_a_pass_another_builder_recorded_is_run_from_its_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    repo = _Repo()
    repo.state |= {bs.CURSOR_KEY: "2", edge_pass.EDGES_OWED_KEY: "workers"}
    asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert _passes(calls) == ([], ["a.cpp", "b.cpp"])
    assert repo.state[edge_pass.EDGES_OWED_KEY] == ""


def _python(
    monkeypatch: pytest.MonkeyPatch,
    repo: _Repo,
    paths: list[str],
    below: Any,
    on_live: Any = lambda: None,
) -> list[int]:
    """`paths` are the live Python files; `below(call number)` answers which are below a
    rewritten class, and `on_live()` runs when the live paths are read. Returns the
    version each read asked from."""
    asked: list[int] = []

    async def live(*_a: Any) -> list[str]:
        on_live()
        return paths if sequential_reads_active() else []  # a replica behind the index

    async def read(_repo: Any, _o: str, _n: str, python: set[str], since: int) -> list[str]:
        asked.append(since)
        return below(len(asked))

    monkeypatch.setattr(repo, "live_paths_for_lang", live)
    monkeypatch.setattr(edge_pass, "below_rewritten_classes", read)
    return asked


def test_an_edge_slice_that_died_keeps_the_version_its_subclasses_are_found_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ["a.py", "b.py"]
    _wire(monkeypatch, paths, _Real())
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "2"

    def below(n: int) -> list[str]:
        if n == 1:
            raise RuntimeError("the process went away")
        return []

    asked = _python(monkeypatch, repo, paths, below)
    with pytest.raises(RuntimeError):
        asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert "git_head" not in repo.state
    asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert asked[0] == asked[1] and repo.state["git_head"]


def test_the_files_below_rewritten_classes_are_resolved_again_within_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = [f"{c}.py" for c in "abcde"]
    calls = _wire(monkeypatch, paths, _Real())
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "5"
    wrote = [paths[1:]]  # the round that takes every subclass ends the pass's work

    def below(_n: int) -> list[str]:
        owed = repo.state[edge_pass.EDGES_OWED_KEY].split(":")
        return wrote[0] if owed[3] == "0" else []

    asked = _python(monkeypatch, repo, paths, below)
    sizes = []
    for _ in range(10):
        before = len(calls)
        asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, max_files=2))
        sizes.append(len(calls) - before)
        if "git_head" in repo.state:
            break
    # Five files, then the four below, two a pass: none twice in its step, none left out.
    assert _passes(calls) == ([], paths + paths[1:])
    assert max(sizes) == 2 and repo.state["git_head"]
    assert asked[-1] > asked[0]  # the second round reads from the first one's start


def test_the_budget_stops_the_files_below_rewritten_classes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _wire(monkeypatch, ["a.py"], _Real())
    repo = _Repo()
    owed = "first-index:1:5:0:0:"
    repo.state |= {bs.CURSOR_KEY: "1", edge_pass.EDGES_OWED_KEY: owed}
    listed: list[str] = []
    asked = _python(
        monkeypatch, repo, ["a.py"], lambda _n: ["a.py"], on_live=lambda: listed.append("live")
    )
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, stop_after=0.0))
    assert progress["partial"] is True and calls == []
    assert listed == asked == []  # both can read the whole hierarchy: neither starts late
    assert repo.state[edge_pass.EDGES_OWED_KEY] == owed and "git_head" not in repo.state


def test_a_round_that_spends_the_budget_starts_no_other_walk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import ingest as ing

    _wire(monkeypatch, ["a.py"], _Real())
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    async def ingest_file(*_a: Any, **_kw: Any) -> Any:
        clock[0] = 6.0  # six seconds of a five-second budget
        return SimpleNamespace(error="")

    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    repo = _Repo()
    repo.state |= {bs.CURSOR_KEY: "1", edge_pass.EDGES_OWED_KEY: "first-index:1:5:0:0:"}
    asked = _python(monkeypatch, repo, ["a.py"], lambda n: ["a.py"] if n == 1 else [])
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, stop_after=5.0))
    assert progress["partial"] is True and len(asked) == 1
    assert repo.state[edge_pass.EDGES_OWED_KEY].split(":")[3] == "1"  # the round counts
    clock[0] = 0.0
    asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, stop_after=5.0))
    assert len(asked) == 2 and repo.state["git_head"]


@pytest.mark.parametrize("written_in", ["the pass", "a round"])
def test_a_base_written_by_a_worker_whose_clock_is_behind_reaches_its_subclass(
    monkeypatch: pytest.MonkeyPatch, written_in: str
) -> None:
    """Each slice runs on a worker whose clock is behind the last one's. `Leaf` resolves
    before `Middle`'s base is written, by a later slice: it is resolved again after."""
    from server.code.app.index import ingest as ing
    from server.code.store.index import build_row

    leaf, middle, other = "a.py", "b.py", "c.py"
    bases = {leaf: [("Leaf", "Middle")], middle: [("Middle", "Base")], other: []}
    if written_in == "a round":  # `Middle` is in the round for its other base
        bases |= {middle: [("Middle", "Other")], other: [("Other", "Root")]}
    paths = [leaf, middle, other]
    _wire(monkeypatch, paths, _Real())
    clock = [1_000]
    monkeypatch.setattr(time, "time_ns", lambda: clock[0])
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    resolved: list[str] = []

    async def ingest_file(_repo: Any, org: str, ns: str, *, path: str, **_kw: Any) -> Any:
        resolved.append(path)
        wrote = list(bases[path])
        if path == middle and resolved.count(middle) == 2:
            wrote.append(("Middle", "Base"))
        for frm, to in wrote:
            if (frm, to) not in rows:  # an unchanged edge keeps its row
                rows[frm, to] = build_row(
                    "code_edges",
                    org=org,
                    namespace=ns,
                    edge_kind="inherits",
                    from_symbol_id=frm,
                    to_symbol_id=to,
                    path=path,
                )
        return SimpleNamespace(error="")

    class _Edges(_Repo):
        async def live_paths_for_lang(self, *_a: Any) -> list[str]:
            return paths

        async def inherits_written_since(
            self, _o: str, _n: str, since: int, *, after: str = ""
        ) -> list[tuple[str, str]]:
            new = {r["from_symbol_id"]: r["path"] for r in rows.values() if r["version"] >= since}
            return sorted((c, p) for c, p in new.items() if c > after)

        async def edges_for_symbols(self, _o: str, _n: str, ids: list[str], **_kw: Any) -> Any:
            return [r for r in rows.values() if r["to_symbol_id"] in ids]

    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    repo = _Edges()
    repo.state[bs.CURSOR_KEY] = "3"
    for _ in range(20):
        asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, max_files=1))
        clock[0] -= 1
        if "git_head" in repo.state:
            break
    assert repo.state["git_head"]
    if written_in == "a round":
        assert ("Middle", "Base") in rows and resolved.count(middle) >= 2
        written = [i for i, p in enumerate(resolved) if p == middle][1]
    else:
        written = resolved.index(middle)
    assert leaf in resolved[written + 1 :]


def test_a_failed_file_is_tried_again_after_the_budget_ran_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import ingest as ing

    _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    clock = [0.0]
    tried: list[str] = []

    async def ingest_file(_repo: Any, _o: str, _n: str, *, path: str, **_kw: Any) -> Any:
        tried.append(path)
        clock[0] = 10.0  # the budget runs out inside the first round
        if path == "a.cpp":
            raise RuntimeError("read timed out")
        return SimpleNamespace(error="")

    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    # the process clock: the slice rounds and the edge pass both read it
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "2"
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, stop_after=5.0))
    # the pass moves past it for good, so it gets its second try, as in the backfill
    assert sorted(tried) == ["a.cpp", "a.cpp", "b.cpp"]
    assert progress["edge_errors"] == 1 and progress["edges_done"] == 2


@pytest.mark.parametrize(("failures", "errors"), [(1, 0), (2, 1)])
def test_a_file_that_fails_in_the_edge_pass_is_tried_again_then_reported(
    monkeypatch: pytest.MonkeyPatch, failures: int, errors: int
) -> None:
    from server.code.app.index import ingest as ing

    _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    tried: list[str] = []

    async def ingest_file(_repo: Any, _o: str, _n: str, *, path: str, **_kw: Any) -> Any:
        tried.append(path)
        if path == "a.cpp" and tried.count(path) <= failures:
            raise RuntimeError("read timed out")
        return SimpleNamespace(error="")

    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "2"
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert sorted(tried) == ["a.cpp", "a.cpp", "b.cpp"]
    assert progress.get("edge_errors", 0) == errors
    assert progress["stage"] == "ready"  # a file that always fails does not hold the index


def test_a_file_whose_edge_extraction_returned_an_error_is_tried_again_then_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ingest_file` returns a parse or extraction failure in its stats, not raised."""
    from server.code.app.index import ingest as ing

    _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    tried: list[str] = []

    async def ingest_file(_repo: Any, _o: str, _n: str, *, path: str, **_kw: Any) -> Any:
        tried.append(path)
        error = "edges: parse failed" if path == "a.cpp" else ""
        return SimpleNamespace(error=error, skipped=False)

    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "2"
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert sorted(tried) == ["a.cpp", "a.cpp", "b.cpp"]
    assert progress["edge_errors"] == 1


def test_a_parse_the_edge_pass_declines_is_neither_tried_again_nor_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file whose parse fails is skipped with its error: the index phase kept it as a
    success, and its live edges stay as they are."""
    from server.code.app.index import ingest as ing

    _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    tried: list[str] = []

    async def ingest_file(_repo: Any, _o: str, _n: str, *, path: str, **_kw: Any) -> Any:
        tried.append(path)
        error = "parse: grammar failed" if path == "a.cpp" else ""
        return SimpleNamespace(error=error, skipped=bool(error))

    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "2"
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert sorted(tried) == ["a.cpp", "b.cpp"]
    assert progress.get("edge_errors", 0) == 0
    assert progress["stage"] == "ready"


def _parse_fails(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    """Every parse `ingest_file` makes raises `error`."""
    from server.code.app.index import ingest_parse

    def parse(path: str, source: bytes) -> Any:
        raise error

    monkeypatch.setattr(ingest_parse, "_parser_for", lambda path, lang: parse)


_PARSES_THAT_MAY_PASS = [
    pytest.param(lambda: ParseTimeout("no answer", ran=False), id="timeout-not-ran"),
    pytest.param(lambda: LockGaveUp("the wait for the lock ran out"), id="lock"),
    pytest.param(lambda: not_ran(RuntimeError("the parse process failed")), id="not-ran"),
]


@pytest.mark.parametrize("error", _PARSES_THAT_MAY_PASS)
def test_an_edge_pass_parse_that_did_not_run_is_tried_again_then_reported(
    monkeypatch: pytest.MonkeyPatch, error: Any
) -> None:
    """The index phase parsed the file; a later parse may pass where the edge pass's
    could not run, so the file is retried and counted rather than kept with its old
    edges."""
    from server.code.app.index import ingest as ing

    real = ing.ingest_file
    _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    _parse_fails(monkeypatch, error())
    tried: list[str] = []

    async def ingest_file(repo: Any, o: str, n: str, *, path: str, **kw: Any) -> Any:
        tried.append(path)
        if path == "a.cpp" and kw.get("edges_only"):
            return await real(repo, o, n, path=path, **kw)
        return SimpleNamespace(error="", skipped=False)

    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "2"
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert sorted(tried) == ["a.cpp", "a.cpp", "b.cpp"]
    assert progress["edge_errors"] == 1
    assert progress["stage"] == "ready"


@pytest.mark.parametrize(("timeouts", "errors"), [(1, 0), (2, 1)], ids=["once", "twice"])
def test_an_edge_pass_source_read_that_timed_out_is_tried_again_then_reported(
    monkeypatch: pytest.MonkeyPatch, timeouts: int, errors: int
) -> None:
    """A source read that timed out costs its file, not the slice: the file is read once
    more, and counted when that read times out too."""
    from server.code.app.index import gitrepo

    calls = _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    reads: list[str] = []

    async def show_file(git_dir: str, head: str, path: str, max_bytes: int = 0) -> bytes:
        reads.append(path)
        if path == "a.cpp" and reads.count(path) <= timeouts:
            raise gitrepo.GitTimedOut("git show timed out")
        return b"int x;"

    monkeypatch.setattr(gitrepo, "show_file", show_file)
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "2"
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert sorted(reads) == ["a.cpp", "a.cpp", "b.cpp"]
    assert sorted(_passes(calls)[1]) == ["a.cpp", "b.cpp"][errors:]
    assert progress.get("edge_errors", 0) == errors
    assert progress["stage"] == "ready"


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(lambda: ParseTimeout("parse ran past 1 CPU seconds"), id="timeout"),
        pytest.param(lambda: ValueError("grammar failed"), id="ran"),
    ],
)
def test_an_edge_pass_parse_that_ran_and_failed_is_skipped(
    monkeypatch: pytest.MonkeyPatch, error: Any
) -> None:
    """A parse that ran and failed, including one that ran past its limit, fails the same
    way again: the file keeps its live edges and is neither retried nor reported."""
    from server.code.app.index import ingest as ing

    real = ing.ingest_file
    _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    _parse_fails(monkeypatch, error())
    tried: list[str] = []

    async def ingest_file(repo: Any, o: str, n: str, *, path: str, **kw: Any) -> Any:
        tried.append(path)
        if path == "a.cpp" and kw.get("edges_only"):
            return await real(repo, o, n, path=path, **kw)
        return SimpleNamespace(error="", skipped=False)

    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "2"
    progress = asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert sorted(tried) == ["a.cpp", "b.cpp"]
    assert progress.get("edge_errors", 0) == 0
    assert progress["stage"] == "ready"


class _LaggingRepo(_Repo):
    """A replica behind this process's writes answers the reads that are not sequential."""

    def __init__(self, stale: dict[str, str]) -> None:
        super().__init__()
        self.stale = stale

    async def get_state(self, org: str, ns: str, key: str) -> str:
        if key in self.stale and not sequential_reads_active():
            return self.stale[key]
        return await super().get_state(org, ns, key)


def test_a_first_index_started_over_reads_its_reset_cursor_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A force-push dropped the pinned commit: a replica that still holds the old cursor
    would make the slice skip the new tree's files and resolve their edges alone."""
    from server.code.app.index import gitrepo

    async def is_ancestor(_git_dir: str, _a: str, _b: str) -> bool:
        return False

    monkeypatch.setattr(gitrepo, "is_ancestor", is_ancestor)
    calls = _wire(monkeypatch, ["a.cpp"], _Real())
    repo = _LaggingRepo({bs.CURSOR_KEY: "1"})
    repo.state |= {bs.HEAD_KEY: "c" * 40, bs.CURSOR_KEY: "1"}
    head = asyncio.run(bs.first_index_head(_cfg(), repo, "f" * 40))
    asyncio.run(bs.index_slice(_cfg(), repo, head))
    assert _passes(calls) == (["a.cpp"], ["a.cpp"])
    assert repo.state["git_head"] == "f" * 40


@pytest.mark.parametrize("start", ["queued", "cloning"])
def test_a_first_index_stopped_after_its_watermark_leaves_a_stage_the_next_pass_settles(
    monkeypatch: pytest.MonkeyPatch, start: str
) -> None:
    """A one-file entry finishes both phases in one slice; the pass stops while it
    clears the edge pass's position, after the watermark."""
    _wire(monkeypatch, ["a.cpp"], _Real())

    class _Stops(_Repo):
        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            if key == edge_pass.EDGES_OWED_KEY and not value and "git_head" in self.state:
                raise TimeoutError("cleanup timed out")
            await super().set_state(org, ns, key, value, detail)

    repo = _Stops(embeddable=1, embedded=1)
    repo.state[bs.STAGE_KEY] = start
    with pytest.raises(TimeoutError):
        asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, max_files=2))
    assert repo.state["git_head"] == "f" * 40
    assert asyncio.run(bs.maybe_finish_embedding(_cfg(), repo)) == "ready"


def test_rows_a_failed_write_left_out_keep_the_edge_pass_where_it_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import round_reads

    _wire(monkeypatch, ["a.cpp"], _Real())

    async def leave(reads: Any, *_exc: Any) -> None:
        reads.dropped = RuntimeError("the insert left rows out")

    monkeypatch.setattr(round_reads.RoundReads, "__aexit__", leave)
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "1"
    with pytest.raises(RuntimeError, match="left rows out"):
        asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40))
    assert repo.state[edge_pass.EDGES_OWED_KEY].startswith("first-index:0:")
    assert "git_head" not in repo.state


def test_the_reason_another_builder_recorded_outlives_an_edge_slice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later CLI run may decline a pass, but not one recorded by side-by-side workers."""
    _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    repo = _Repo()
    repo.state |= {bs.CURSOR_KEY: "2", edge_pass.EDGES_OWED_KEY: "workers"}
    asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, max_files=1))
    owed = repo.state[edge_pass.EDGES_OWED_KEY]
    assert owed.startswith("workers:1:") and edge_pass.owed_reason(owed) == "workers"


@pytest.mark.parametrize("contained", [True, False])
def test_a_first_index_stays_at_its_commit_while_the_branch_contains_it(
    monkeypatch: pytest.MonkeyPatch, contained: bool
) -> None:
    from server.code.app.index import gitrepo

    async def is_ancestor(_git_dir: str, _a: str, _b: str) -> bool:
        return contained

    monkeypatch.setattr(gitrepo, "is_ancestor", is_ancestor)
    repo = _Repo()
    repo.state[bs.HEAD_KEY] = "c" * 40  # a sample run's: it counts no file
    assert asyncio.run(bs.first_index_head(_cfg(), repo, "a" * 40)) == "a" * 40
    repo.state |= {bs.HEAD_KEY: "", bs.CURSOR_KEY: "3"}  # an N-1 slice, at no pinned commit
    assert asyncio.run(bs.first_index_head(_cfg(), repo, "a" * 40)) == "a" * 40
    assert repo.state[bs.CURSOR_KEY] == ""  # it counted a tree no row names
    owed = "first-index:7:5:0:0:"
    repo.state |= {edge_pass.EDGES_OWED_KEY: owed, bs.CURSOR_KEY: "9"}
    head = asyncio.run(bs.first_index_head(_cfg(), repo, "b" * 40))
    assert head == repo.state[bs.HEAD_KEY] == ("a" if contained else "b") * 40
    # Another tree: the cursor and the position counted files of the one that is gone.
    assert repo.state[edge_pass.EDGES_OWED_KEY] == (owed if contained else "first-index")
    assert repo.state[bs.CURSOR_KEY] == ("9" if contained else "")


def test_a_pin_of_other_path_prefixes_starts_the_first_index_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cursor and the edge pass's position counted the files the old prefixes listed
    at the pinned commit: the entry's prefixes list others, so the index starts over."""
    from server.code.app.index import gitrepo

    async def is_ancestor(_git_dir: str, _a: str, _b: str) -> bool:
        return True

    monkeypatch.setattr(gitrepo, "is_ancestor", is_ancestor)
    repo = _Repo()
    repo.state |= {
        bs.HEAD_KEY: "a" * 40,
        bs.CURSOR_KEY: "9",
        edge_pass.EDGES_OWED_KEY: "first-index:7:5:0:0:",
    }
    repo.details[bs.HEAD_KEY] = "lib/"
    assert asyncio.run(bs.first_index_head(_cfg(), repo, "b" * 40)) == "b" * 40
    assert repo.state[bs.CURSOR_KEY] == ""
    assert repo.state[edge_pass.EDGES_OWED_KEY] == "first-index"
    assert repo.details[bs.HEAD_KEY] == bs.pin_selection(_cfg())


def test_reordered_or_repeated_path_prefixes_keep_the_first_index_cursor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same prefixes in another order, or one listed twice, select the same files."""
    from dataclasses import replace

    from server.code.app.index import gitrepo

    async def is_ancestor(_git_dir: str, _a: str, _b: str) -> bool:
        return True

    monkeypatch.setattr(gitrepo, "is_ancestor", is_ancestor)
    repo = _Repo()
    repo.state |= {bs.HEAD_KEY: "a" * 40, bs.CURSOR_KEY: "9"}
    repo.details[bs.HEAD_KEY] = bs.pin_selection(replace(_cfg(), path_prefixes=("src/", "lib/")))
    cfg = replace(_cfg(), path_prefixes=("lib/", "src/", "lib/"))
    assert asyncio.run(bs.first_index_head(cfg, repo, "b" * 40)) == "a" * 40
    assert repo.state[bs.CURSOR_KEY] == "9"


def test_a_cursor_an_older_build_left_starts_the_first_index_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An N-1 slice indexed `b.cpp` at a commit no row names, then the branch gained
    `a.cpp` before it: resumed at its cursor, the index would take `a.cpp`'s edges alone
    and set a watermark with no rows for it."""
    calls = _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    repo = _Repo()
    repo.state[bs.CURSOR_KEY] = "1"
    for _ in range(2):
        head = asyncio.run(bs.first_index_head(_cfg(), repo, "f" * 40))
        asyncio.run(bs.index_slice(_cfg(), repo, head))
        if "git_head" in repo.state:
            break
    assert _passes(calls) == (["a.cpp", "b.cpp"], ["a.cpp", "b.cpp"])
    assert repo.state["git_head"] == "f" * 40


@pytest.mark.parametrize("slow", ["live paths", "walk"])
def test_a_discovery_that_spends_the_budget_still_resolves_a_round_each_slice(
    monkeypatch: pytest.MonkeyPatch, slow: str
) -> None:
    """Finding the files below rewritten classes reads from the first page in every
    slice; a discovery query that alone outlasts the budget must not stop every slice
    before its first file."""
    paths = ["a.py", "b.py", "c.py"]
    calls = _wire(monkeypatch, paths, _Real())
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    repo = _Repo()
    repo.state |= {bs.CURSOR_KEY: "3", edge_pass.EDGES_OWED_KEY: "first-index:3:5:0:0:"}

    def spend(step: str) -> None:
        if step == slow:
            clock[0] = 6.0  # six seconds of a five-second budget

    def below(_n: int) -> list[str]:
        spend("walk")
        owed = repo.state[edge_pass.EDGES_OWED_KEY].split(":")
        return ["b.py", "c.py"] if owed[3] == "0" else []

    asked = _python(monkeypatch, repo, paths, below, on_live=lambda: spend("live paths"))
    for _ in range(3):
        clock[0] = 0.0  # the next pass
        asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, stop_after=5.0))
        if "git_head" in repo.state:
            break
    assert _passes(calls)[1] == ["b.py", "c.py"]  # one round a slice
    assert len(asked) == 3  # a cut slice walks once; the last walks again to end the round
    assert repo.state["git_head"] == "f" * 40


def test_a_pass_that_starts_a_first_index_over_counts_its_files_from_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A force-push dropped the pinned commit: the cursor the pass counts from is the
    one the re-pin reset, not the one the old tree left."""
    import contextlib

    from server.code.app.index import gitrepo, ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, RepoPass

    async def is_ancestor(_git_dir: str, _a: str, _b: str) -> bool:
        return False

    async def index_slice(_cfg: Any, _repo: Any, _head: str, **_kw: Any) -> dict[str, Any]:
        return {"stage": "indexing", "done": 400, "total": 1000}

    monkeypatch.setattr(gitrepo, "is_ancestor", is_ancestor)
    monkeypatch.setattr(bs, "index_slice", index_slice)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 400)
    monkeypatch.setattr(ingest_pass, "git_text_source", lambda *_a: contextlib.nullcontext())
    repo = _Repo()
    repo.state |= {bs.CURSOR_KEY: "800", bs.HEAD_KEY: "a" * 40}
    plan = RepoPass(_cfg(), repo, "b" * 40, "", True, bootstrap=True)
    result = CodeIngestResult()
    asyncio.run(ingest_pass._bootstrap_leg(plan, result, SimpleNamespace(stop_after=None)))
    assert result.bootstrap_files == result.files_done == result.files_planned == 400


def test_a_pass_whose_plan_missed_the_watermark_leaves_the_finished_index_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan read the watermark from a replica behind the slice that wrote it. A slice
    would start the first index again and leave the entry `indexing`, which no later pass
    settles: the next plan sees the watermark and runs no slice."""
    import contextlib

    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, RepoPass

    calls = _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 2)
    monkeypatch.setattr(ingest_pass, "git_text_source", lambda *_a: contextlib.nullcontext())
    repo = _LaggingRepo({"git_head": ""})
    head = "f" * 40
    asyncio.run(bs.index_slice(_cfg(), repo, head))  # both files
    asyncio.run(bs.index_slice(_cfg(), repo, head))  # their edges
    assert repo.state["git_head"] == head and repo.state[bs.STAGE_KEY] == "ready"
    done = len(calls)
    plan = RepoPass(_cfg(), repo, head, "", True, bootstrap=True)
    asyncio.run(
        ingest_pass._bootstrap_leg(plan, CodeIngestResult(), SimpleNamespace(stop_after=None))
    )
    assert len(calls) == done and repo.state[bs.STAGE_KEY] == "ready"


@pytest.mark.parametrize("held", [True, False])
def test_a_first_index_keeps_its_commit_when_git_cannot_answer(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """Only a commit the branch no longer holds starts the index over; a mirror git
    could not read for a commit it holds fails the pass, which asks again next time."""
    from server.code.app.index import gitrepo

    async def is_ancestor(_git_dir: str, _a: str, _b: str) -> None:
        return None

    async def has_commit(_git_dir: str, _sha: str) -> bool:
        return held

    monkeypatch.setattr(gitrepo, "is_ancestor", is_ancestor)
    monkeypatch.setattr(gitrepo, "has_commit", has_commit)
    repo = _Repo()
    owed = "first-index:7:5:0:0:"
    repo.state |= {bs.CURSOR_KEY: "800", bs.HEAD_KEY: "a" * 40, edge_pass.EDGES_OWED_KEY: owed}
    if held:
        with pytest.raises(RuntimeError, match="cannot tell"):
            asyncio.run(bs.first_index_head(_cfg(), repo, "b" * 40))
    else:  # a re-clone after a history rewrite: the commit is gone
        assert asyncio.run(bs.first_index_head(_cfg(), repo, "b" * 40)) == "b" * 40
    assert repo.state[bs.HEAD_KEY] == ("a" if held else "b") * 40
    assert repo.state[bs.CURSOR_KEY] == ("800" if held else "")
    assert repo.state[edge_pass.EDGES_OWED_KEY] == (owed if held else "first-index")


class _LosesAWrite(_Repo):
    """Its first insert does not land."""

    def __init__(self) -> None:
        super().__init__()
        self.written: list[str] = []
        self.lost = False

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        if not self.lost:
            self.lost = True
            raise ConnectionError("the insert did not land")
        self.written += [r["path"] for r in rows]


def test_a_slice_whose_round_lost_a_write_fails_before_its_cursor_moves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file's rows reach the round's row cap, so its insert writes the buffer, and that
    write does not land. The file's error is counted and the slice goes on. Fails when the
    cursor moves past the slice anyway: the rows the write held, of any file of the round,
    are never written. The slice raises instead, and the next pass indexes it again."""
    from server.code.app.index import ingest as ing

    monkeypatch.setattr(settings, "code_ingest_round_files", 0)  # one round, no prefetch
    monkeypatch.setattr(settings, "code_ingest_round_write_rows", 1)
    _wire(monkeypatch, ["a.cpp", "b.cpp", "c.cpp"], _Real())

    async def ingest_file(repo: Any, org: str, ns: str, **kw: Any) -> Any:
        await repo.insert_rows("code_chunks", [{"path": kw["path"]}])
        return SimpleNamespace(embedded=1, embed_stubs=0)

    monkeypatch.setattr(ing, "ingest_file", ingest_file)
    repo = _LosesAWrite()
    with pytest.raises(ConnectionError):
        asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, max_files=2))
    assert len(repo.written) == 1 and bs.CURSOR_KEY not in repo.state

    asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, max_files=2))
    assert sorted(repo.written[1:]) == ["a.cpp", "b.cpp"]
    assert repo.state[bs.CURSOR_KEY] == "2"


def test_a_slice_stores_stubs_while_the_breaker_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _wire(monkeypatch, ["a.cpp", "b.cpp"], _Real())
    bs.open_embed_breaker()
    asyncio.run(bs.index_slice(_cfg(), _Repo(), "f" * 40, max_files=1))
    assert calls and all(c["embedder"] is None for c in calls)


def test_a_slice_the_provider_answered_nothing_opens_the_breaker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _wire(monkeypatch, ["a.cpp", "b.cpp", "c.cpp"], _Real(), provider_answers=False)
    repo = _Repo()
    asyncio.run(bs.index_slice(_cfg(), repo, "f" * 40, max_files=2))
    assert all(c["embedder"] is not None for c in calls)  # this slice tried
    assert bs.embed_breaker_open()
    assert repo.stages[-1][1]["embed_stubs"] == 2


def test_the_last_slice_is_embedding_below_the_threshold_and_ready_above(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _wire(monkeypatch, ["a.cpp"], _Real())
    behind = _Repo(embeddable=100, embedded=41)
    progress = asyncio.run(bs.index_slice(_cfg(), behind, "f" * 40))
    assert progress["stage"] == "embedding"
    stage, detail = behind.stages[-1]
    assert stage == "embedding"
    assert detail["chunks"] == 100 and detail["embedded"] == 41
    assert detail["embedding_coverage"] == pytest.approx(0.41)
    assert detail["total"] == 1 and detail["head"] == "f" * 12
    assert behind.state["git_head"] == "f" * 40 and behind.state["stamps"] == "recorded"
    assert behind.state[bs.CURSOR_KEY] == ""

    covered = _Repo(embeddable=100, embedded=96)
    progress = asyncio.run(bs.index_slice(_cfg(), covered, "f" * 40))
    assert progress["stage"] == "ready"
    assert covered.stages[-1][0] == "ready"


def test_the_ingest_pass_moves_embedding_to_ready_when_covered() -> None:
    repo = _Repo(embeddable=100, embedded=50)
    repo.state[bs.STAGE_KEY] = "embedding"
    assert asyncio.run(bs.maybe_finish_embedding(_cfg(), repo)) == "embedding"
    assert repo.stages[-1][1]["embedding_coverage"] == pytest.approx(0.5)  # refreshed
    repo.cov = (100, 95)
    assert asyncio.run(bs.maybe_finish_embedding(_cfg(), repo)) == "ready"
    assert repo.state[bs.STAGE_KEY] == "ready"
    # not in that stage: nothing read, nothing written
    n = len(repo.stages)
    assert asyncio.run(bs.maybe_finish_embedding(_cfg(), repo)) == ""
    assert len(repo.stages) == n


def test_the_ingest_pass_leaves_a_queued_entry_alone() -> None:
    """With or without a watermark: the first build or a full backfill owns it."""
    repo = _Repo(embeddable=100, embedded=100)
    repo.state[bs.STAGE_KEY] = "queued"
    assert asyncio.run(bs.maybe_finish_embedding(_cfg(), repo)) == ""
    repo.state["git_head"] = "f" * 40
    assert asyncio.run(bs.maybe_finish_embedding(_cfg(), repo)) == ""
    assert repo.state[bs.STAGE_KEY] == "queued" and not repo.stages


# ---- recovery batch ------------------------------------------------------------


def test_recovery_batch_is_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.workers import embed_recovery as rec

    monkeypatch.setattr(settings, "code_embed_recovery_batch", 250)
    assert rec._batch() == 250


# ---- coverage on the polled surfaces and the search note --------------------------


def test_coverage_fields_come_from_the_counts_read() -> None:
    from server.code.app.index_status import coverage_fields

    f = coverage_fields(
        {"code_chunks": 120, "code_chunks_embedded": 41, "code_chunks_embeddable": 100}
    )
    assert f == {"chunks_total": 120, "chunks_embedded": 41, "embedding_coverage": 0.41}
    # a stored counts row without the coverage keys: fully covered, no note
    assert coverage_fields({"code_chunks": 5})["embedding_coverage"] == 1.0
    assert coverage_fields({})["embedding_coverage"] == 1.0


def test_counts_cache_is_short_while_building_and_long_otherwise() -> None:
    from server.code.app.index_status import _counts_max_age_s

    assert _counts_max_age_s({bs.STAGE_KEY: {"value": "embedding"}}) == 60.0
    assert _counts_max_age_s({bs.STAGE_KEY: {"value": "indexing"}}) == 60.0
    assert _counts_max_age_s({bs.STAGE_KEY: {"value": "ready"}}) == 600.0
    assert _counts_max_age_s({}) == 600.0


class _CountsRepo:
    def __init__(self, counts: dict[str, int] | None) -> None:
        self.counts = counts

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return {}

    async def table_counts(self, org: str, ns: str, **kw: Any) -> dict[str, int]:
        if self.counts is None:
            raise RuntimeError("counts unavailable")
        return self.counts


def _note(counts: dict[str, int] | None) -> str:
    from server.code.app import common as cc

    cc._COVERAGE_NOTE_CACHE.clear()
    return asyncio.run(cc.embedding_coverage_note(_CountsRepo(counts), ORG, NS))  # type: ignore[arg-type]


def test_search_note_appears_below_the_threshold_and_not_above() -> None:
    behind = {"code_chunks": 100, "code_chunks_embedded": 41, "code_chunks_embeddable": 100}
    assert _note(behind) == "lexical only until embeddings finish (41% embedded)"
    covered = {"code_chunks": 100, "code_chunks_embedded": 96, "code_chunks_embeddable": 100}
    assert _note(covered) == ""
    assert _note(None) == ""  # fails open: a note never sinks an answer


def test_search_note_is_cached_per_namespace() -> None:
    from server.code.app import common as cc

    behind = {"code_chunks": 100, "code_chunks_embedded": 41, "code_chunks_embeddable": 100}
    assert _note(behind).startswith("lexical only")
    # a second call inside the TTL does not read again (the repo would raise)
    again = asyncio.run(cc.embedding_coverage_note(_CountsRepo(None), ORG, NS))  # type: ignore[arg-type]
    assert again.startswith("lexical only")
    cc._COVERAGE_NOTE_CACHE.clear()


def _published_counts(embedded: int) -> str:
    return json.dumps(
        {"code_chunks": 100, "code_chunks_embeddable": 100, "code_chunks_embedded": embedded}
    )


@pytest.mark.asyncio
async def test_search_note_reuses_the_shared_row_and_warms_table_counts() -> None:
    from server.code.app.common import embedding_coverage_note
    from server.code.store.index import CodeRepo, counts_fingerprint

    # The published row still serves while the worker catches up with the new head.
    counts = _published_counts(41)
    state = {"git_head": "new", "table_counts": (counts, "old||||", 1)}
    ch = serve_state(RecordingCH(), {NS: state})
    ch.on("state_key = 'table_counts'", [{"state_value": counts}])
    repo = CodeRepo(ch)
    note = await embedding_coverage_note(repo, ORG, NS)
    assert note == "lexical only until embeddings finish (41% embedded)"
    # A reader with the head's fingerprint can use the counts without any further I/O.
    fingerprint = counts_fingerprint({"git_head": {"value": "new"}})
    assert await repo.table_counts(ORG, NS, fingerprint=fingerprint) == json.loads(counts)
    assert [call.kind for call in ch.calls] == ["query_all"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("before", "after", "elapsed"), [(41, 96, 61), (41, 96, 1), (96, 41, 1)])
async def test_search_note_observes_counts_republished_at_the_same_head(
    monkeypatch: pytest.MonkeyPatch, before: int, after: int, elapsed: int
) -> None:
    from server.code.app.common import embedding_coverage_note
    from server.code.app.index_status import _counts_max_age_s
    from server.code.store.index import CodeRepo, counts_fingerprint, status
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock()
    monkeypatch.setattr(status.time, "monotonic", clock.monotonic)
    state = {"git_head": "a", "table_counts": _published_counts(before)}
    state[bs.STAGE_KEY] = "ready" if bs.is_searchable(before / 100) else "embedding"
    ch = serve_state(RecordingCH(), {NS: state})
    repo = CodeRepo(ch)
    # A status read warms the counts cache before the first search.
    snapshot = await repo.all_state(ORG, NS)
    fingerprint = counts_fingerprint(snapshot)
    counts = await repo.table_counts(
        ORG,
        NS,
        fingerprint=fingerprint,
        max_age_s=_counts_max_age_s(snapshot),
        shared_state=snapshot["table_counts"],
    )
    assert counts["code_chunks_embedded"] == before

    state[bs.STAGE_KEY] = "ready" if bs.is_searchable(after / 100) else "embedding"
    state["table_counts"] = _published_counts(after)
    clock.advance(elapsed)
    note = await embedding_coverage_note(repo, ORG, NS)
    assert note == ("" if after == 96 else "lexical only until embeddings finish (41% embedded)")
    counts = await repo.table_counts(ORG, NS, fingerprint=fingerprint)
    assert counts["code_chunks_embedded"] == after
    assert [call.kind for call in ch.calls] == ["query_all", "query_all"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("stage", "next_head"), [("embedding", "a"), ("ready", "b")])
async def test_search_note_refreshes_counts_on_build_ttl_or_head_change(
    monkeypatch: pytest.MonkeyPatch, stage: str, next_head: str
) -> None:
    from server.code.app.common import embedding_coverage_note
    from server.code.store.index import CodeRepo, status
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock()
    monkeypatch.setattr(status.time, "monotonic", clock.monotonic)
    state = {bs.STAGE_KEY: stage, "git_head": "a", "table_counts": _published_counts(41)}
    ch = serve_state(RecordingCH(), {NS: state})
    ch.on("state_key = 'table_counts'", lambda *_: [{"state_value": state["table_counts"]}])
    repo = CodeRepo(ch)
    assert (await embedding_coverage_note(repo, ORG, NS)).startswith("lexical only")
    state.update(git_head=next_head, table_counts=_published_counts(96))
    clock.advance(61)
    assert await embedding_coverage_note(repo, ORG, NS) == ""
    assert [call.kind for call in ch.calls] == ["query_all", "query_all"]


@pytest.mark.asyncio
async def test_search_note_picks_up_counts_published_after_the_state_read() -> None:
    from server.code.app.common import embedding_coverage_note
    from server.code.store.index import CodeRepo

    ch = serve_state(RecordingCH(), {NS: {}})
    ch.on("state_key = 'table_counts'", [{"state_value": _published_counts(41)}])
    assert (await embedding_coverage_note(CodeRepo(ch), ORG, NS)).startswith("lexical only")
    assert [call.kind for call in ch.calls] == ["query_all", "query_one"]


def test_memo_replay_carries_this_calls_note(monkeypatch: pytest.MonkeyPatch) -> None:
    """A search stored while the index was lexical-only must not replay the
    stale sentence once the vector leg is filled, and vice versa."""
    from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
    from server.code.app import common as cc
    from server.code.app.search import handler as h

    monkeypatch.setattr(settings, "code_trace_log_enabled", False)
    stored = CodeSearchOutput(
        results=[], route="hybrid", note="lexical only until embeddings finish (10% embedded)"
    )
    row = {"payload": stored.model_dump_json(), "indexed_commit": "a" * 40}

    async def _as_of(repo: Any, org: str, ns: str) -> dict[str, Any]:
        return {"commit": "a" * 40}

    async def _covered(repo: Any, org: str, ns: str) -> str:
        return ""

    monkeypatch.setattr(h, "embedding_coverage_note", _covered)
    monkeypatch.setattr(cc, "index_as_of", _as_of)
    inp = CodeSearchInput(org=ORG, namespace=NS, query="q")
    across = cc.AsOfAcross(object(), ORG, NS, None)  # type: ignore[arg-type]
    from unittest.mock import AsyncMock

    monkeypatch.setattr("server.code.app.search_memo.get", AsyncMock(return_value=row))
    out = asyncio.run(
        h._probe_memo("key", inp, across, embedding_model="m", started=0.0, scope=h._scope_of(inp))
    )
    assert out is not None
    assert out.route == "hybrid+memo" and out.note == ""


def test_fanout_note_names_the_namespace_that_is_still_embedding() -> None:
    from server.code.api.models_search import CodeSearchInput, CodeSearchOutput
    from server.code.app import search_fanout as fo

    a = CodeSearchOutput(
        results=[], route="hybrid", note="lexical only until embeddings finish (41% embedded)"
    )
    b = CodeSearchOutput(results=[], route="hybrid")
    answered: Any = {"code-a": (a, 10), "code-b": (b, 12)}
    inp = CodeSearchInput(org=ORG, namespace="code-a", query="q", namespaces=["code-a", "code-b"])
    merged = fo.assemble(
        inp,
        ["code-a", "code-b"],
        answered,
        [],
        [],
        0,
        timeout_ms=1000,
        output_model=CodeSearchOutput,
    )
    assert merged.note == "code-a: lexical only until embeddings finish (41% embedded)"


# ---- code.repos carries the server's verdict ---------------------------------


@pytest.mark.asyncio
async def test_code_repos_rows_carry_searchable_at_the_configured_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Code view reads `searchable` instead of copying the threshold: under an
    operator's 0.8, a repository at 0.85 is searchable and one at 0.5 is not."""
    import server.auth.authz as authz
    import server.code.domain.index.repos as repos
    import server.identity.app.namespace_classification as nc
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.api.models_repos import CodeReposInput
    from server.code.app import index_status
    from server.code.app import repos as repos_mod
    from server.operations.base import Role

    monkeypatch.setattr(settings, "code_ready_embed_coverage", 0.8)
    coverage = {"code-above": 0.85, "code-below": 0.5}
    entries = [
        repo_config(
            org=ORG,
            namespace=ns,
            repo=f"acme/{ns}",
            git_branch="main",
            classification="standard",
            org_readable=True,
        )
        for ns in coverage
    ]
    monkeypatch.setattr(repos, "configured_repos", lambda: entries)
    monkeypatch.setattr(index_status, "require_code_intel", lambda: None)

    async def _refresh() -> None:
        return None

    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", _refresh)

    async def _status(cfg: Any) -> Any:
        return SimpleNamespace(
            org=cfg.org,
            namespace=cfg.namespace,
            repo=cfg.repo,
            branch=cfg.git_branch,
            git_head="h",
            clone_head="h",
            fast_tier_lag=0,
            scip_lag=0,
            scip_py_lag=0,
            tier_health=[],
            state={},
            last_refresh_at="",
            counts={},
            chunks_total=100,
            chunks_embedded=int(coverage[cfg.namespace] * 100),
            embedding_coverage=coverage[cfg.namespace],
        )

    monkeypatch.setattr(index_status, "_repo_status", _status)

    async def _allow(
        auth: Any, role: Any, org: Any = None, namespace: Any = None, **_kw: Any
    ) -> None:
        return None

    monkeypatch.setattr(authz, "check_authorized", _allow)

    async def _state(auth: Any) -> Any:
        return repos_mod._DirectoryState({}, {}, {}, {}, None)

    monkeypatch.setattr(repos_mod, "_repo_directory_state", _state)
    index_status.reset_repo_status_cache()
    nc.reset()
    set_current_auth(
        AuthInfo(
            subject="u",
            org=ORG,
            namespaces=tuple(coverage),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        out = await repos_mod.handle_code_repos(CodeReposInput(org=ORG))
    finally:
        set_current_auth(None)
        index_status.reset_repo_status_cache()
        nc.reset()
    assert {r.namespace: r.searchable for r in out.repos} == {
        "code-above": True,
        "code-below": False,
    }
