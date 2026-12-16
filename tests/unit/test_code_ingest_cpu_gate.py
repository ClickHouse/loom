"""The extractor's CPU walks never run on the event loop, and only a few run at once.

Live on image 13.1 `collect_call_names`, a Python walk over the whole parse tree, ran on the
loop in `_edge_names` and in `RoundReads.prefetch`, with up to 8 lanes of edge resolution in
threads queueing the loop's own steps behind them for the interpreter lock.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import pytest

from server.code.app.index import ingest_edges
from server.code.app.index.round_reads import RoundReads
from server.settings import settings


def test_off_loop_runs_at_most_the_setting_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import cpu_gate

    monkeypatch.setattr(settings, "code_ingest_cpu_threads", 2)
    lock = threading.Lock()
    live = peak = 0

    def work(i: int) -> int:
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        threading.Event().wait(0.02)
        with lock:
            live -= 1
        return i

    async def main() -> list[int]:
        return list(await asyncio.gather(*(cpu_gate.off_loop(work, i) for i in range(12))))

    assert asyncio.run(main()) == list(range(12))
    assert peak == 2


def test_off_loop_follows_a_changed_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import cpu_gate

    async def main() -> int:
        monkeypatch.setattr(settings, "code_ingest_cpu_threads", 1)
        first = cpu_gate._gate()
        monkeypatch.setattr(settings, "code_ingest_cpu_threads", 3)
        return 0 if cpu_gate._gate() is first else 1

    assert asyncio.run(main()) == 1


class _NameRepo:
    async def name_candidates(self, org: str, ns: str, names: list[str]) -> dict[str, Any]:
        return {}

    async def name_candidate_views(self, *_: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return {}, {}

    async def edges_for_symbols(self, *_: Any, **__: Any) -> list[Any]:
        return []


def _where_collect_call_names_runs(monkeypatch: pytest.MonkeyPatch, target: Any) -> list[bool]:
    """Whether each call of `collect_call_names` ran on the loop's own thread."""
    real = target.collect_call_names
    on_loop: list[bool] = []
    loop_thread = threading.get_ident()

    def spy(*a: Any, **k: Any) -> Any:
        on_loop.append(threading.get_ident() == loop_thread)
        return real(*a, **k)

    monkeypatch.setattr(target, "collect_call_names", spy)
    return on_loop


def _parsed() -> Any:
    from server.code.domain.extract.treesitter import parse_cpp

    return parse_cpp("src/a.cpp", b"int f() { return 1; }\nint g() { return f() + h(); }\n")


def test_the_edge_stage_collects_call_names_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    on_loop = _where_collect_call_names_runs(monkeypatch, ingest_edges)

    async def main() -> None:
        await ingest_edges._edge_names(_NameRepo(), "o", "n", _parsed(), None)  # type: ignore[arg-type]

    asyncio.run(main())
    assert on_loop == [False]


def test_a_rounds_prefetch_collects_call_names_off_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.domain.extract import edges_treesitter

    on_loop = _where_collect_call_names_runs(monkeypatch, edges_treesitter)

    async def main() -> None:
        reads = RoundReads(_NameRepo(), "o", "n")  # type: ignore[arg-type]
        await reads.prefetch({"src/a.cpp": b"int g() { return h(); }\n"})

    asyncio.run(main())
    assert on_loop and not any(on_loop)
