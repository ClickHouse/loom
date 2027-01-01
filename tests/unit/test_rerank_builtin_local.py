"""The local cross-encoder reranker, `builtin:local[:<alias>]`: which names pass, what a
missing fastembed or an unknown alias refuses, and how a rerank orders, fails open and
keeps an identifier pin's slot. fastembed is stubbed: nothing is downloaded or loaded."""

from __future__ import annotations

import asyncio
import gc
import itertools
import logging
import math
import sys
import threading
import time
import types
import weakref
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

from server.code.api.models_search import CodeSearchInput
from server.core import cut_deadline, request_work
from server.core.read_envelope import LegCoverage
from server.embedding import local_models, local_rerank
from server.identity.api.models import NamespaceRegisterInput
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import rerank as R
from server.memory.app.loom_search import sections
from server.memory.domain.rerank_names import (
    BUILTIN_PICK,
    LOCAL_RERANK_TOP,
    check_rerank_name,
    is_rerank_choice,
)
from server.memory.domain.search_types import RANK_SCORE_PRE_RERANK
from server.observability import degradations
from server.settings import Settings, catalog, settings
from tests.unit.clock_fake import ManualClock

_MEMORY_IDENT = {"org": "o", "namespace": "n", "query": "q"}


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)


@pytest.fixture
def not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: False)


@pytest.fixture
def serving_both(monkeypatch: pytest.MonkeyPatch) -> None:
    """LOOM_LOCAL_RERANKERS lists both pinned aliases (the default lists jina-v1-tiny)."""
    monkeypatch.setattr(settings, "local_rerankers", "jina-v1-tiny,jina-v1-turbo")


@pytest.fixture
def gateway_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "inference_gateway_required", True)
    monkeypatch.setattr(settings, "inference_gateway_hosts", "gateway.example")
    monkeypatch.setattr(settings, "inference_token_url", "")


_BUILDS = [
    lambda v: MemorySearchInput(**_MEMORY_IDENT, rerank=v),
    lambda v: CodeSearchInput(query="q", rerank=v),
    lambda v: KnowledgeSearchInput(org="o", namespace="n", query="q", rerank=v),
    lambda v: NamespaceRegisterInput(
        org="o", namespace="n", owner_email="a@b.c", rerank_endpoint=v
    ),
]


@pytest.mark.parametrize("build", _BUILDS)
@pytest.mark.parametrize(
    "value", ["builtin:local", "builtin:local:jina-v1-tiny", "builtin:local:jina-v1-turbo"]
)
def test_builtin_local_and_each_pinned_alias_are_accepted(
    installed: None, serving_both: None, build: Any, value: str
) -> None:
    built = build(value)
    assert getattr(built, "rerank", None) == value or built.rerank_endpoint == value


def test_builtin_local_is_accepted_while_the_gateway_is_required(
    installed: None, gateway_required: None
) -> None:
    """Nothing leaves the process, unlike Cohere's own API."""
    assert check_rerank_name("builtin:local") == "builtin:local"
    with pytest.raises(ValueError, match="builtin:openai, builtin:local or an endpoint"):
        check_rerank_name("builtin:cohere")  # the refusal names the reranker to use


@pytest.mark.parametrize("cannot_run", ["no fastembed", "none served"])
def test_the_cohere_refusal_suggests_builtin_local_only_where_it_runs(
    monkeypatch: pytest.MonkeyPatch, gateway_required: None, cannot_run: str
) -> None:
    """Advice that names builtin:local where it would be refused too would lead to a
    second 422."""
    if cannot_run == "no fastembed":
        monkeypatch.setattr(catalog, "fastembed_installed", lambda: False)
    else:
        monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)
        monkeypatch.setattr(settings, "local_rerankers", "")
    with pytest.raises(ValueError) as caught:
        check_rerank_name("builtin:cohere")
    assert "rerank with builtin:openai or an endpoint behind the gateway" in str(caught.value)
    assert "builtin:local" not in str(caught.value)


def test_the_cohere_refusal_names_the_served_alias_when_the_default_is_not_served(
    installed: None, gateway_required: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "local_rerankers", "jina-v1-turbo")
    with pytest.raises(ValueError, match="builtin:openai, builtin:local:jina-v1-turbo or an"):
        check_rerank_name("builtin:cohere")
    assert check_rerank_name("builtin:local:jina-v1-turbo") == "builtin:local:jina-v1-turbo"


@pytest.mark.parametrize("build", _BUILDS)
def test_an_unknown_alias_is_refused_listing_the_pinned_ones(installed: None, build: Any) -> None:
    with pytest.raises(ValidationError) as caught:
        build("builtin:local:bge-reranker-base")
    text = str(caught.value)
    assert "bge-reranker-base" in text and "jina-v1-tiny" in text and "jina-v1-turbo" in text


@pytest.mark.parametrize("build", _BUILDS)
def test_an_alias_the_setting_does_not_list_is_refused_naming_it(
    installed: None, monkeypatch: pytest.MonkeyPatch, build: Any
) -> None:
    with pytest.raises(ValidationError) as caught:
        build("builtin:local:jina-v1-turbo")  # pinned, but the default lists jina-v1-tiny alone
    assert "LOOM_LOCAL_RERANKERS lists jina-v1-tiny" in str(caught.value)
    assert build("builtin:local")  # jina-v1-tiny
    monkeypatch.setattr(settings, "local_rerankers", "")
    with pytest.raises(ValidationError, match="builtin:local is off here"):
        build("builtin:local")


def test_the_setting_takes_pinned_aliases_only() -> None:
    assert Settings(_env_file=None).local_reranker_aliases() == ("jina-v1-tiny",)  # type: ignore[call-arg]
    both = Settings(_env_file=None, local_rerankers=" jina-v1-turbo , jina-v1-tiny ")  # type: ignore[call-arg]
    assert both.local_reranker_aliases() == ("jina-v1-turbo", "jina-v1-tiny")
    assert Settings(_env_file=None, local_rerankers="").local_reranker_aliases() == ()  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="LOOM_LOCAL_RERANKERS names 'bge-reranker-base'"):
        Settings(_env_file=None, local_rerankers="jina-v1-tiny,bge-reranker-base")  # type: ignore[call-arg]


@pytest.mark.parametrize("build", _BUILDS)
def test_without_fastembed_a_request_naming_it_is_refused(not_installed: None, build: Any) -> None:
    with pytest.raises(ValidationError, match="local-embedder"):
        build("builtin:local")


def test_a_stored_builtin_local_stays_a_rerank_choice_without_fastembed(
    not_installed: None,
) -> None:
    """A namespace row written on an install with the extra stays a rerank choice, so each
    search plans as with no reranker and names why in `degraded`, instead of reading it as
    an unconfigured endpoint."""
    assert is_rerank_choice("builtin:local")
    assert not is_rerank_choice("builtin:local:gone")
    assert not is_rerank_choice("builtin:localX")


@pytest.mark.parametrize(
    ("name", "alias"),
    [
        ("builtin:local", "jina-v1-tiny"),
        ("builtin:local:", "jina-v1-tiny"),
        ("builtin:local:jina-v1-turbo", "jina-v1-turbo"),
        ("builtin:local:gone", None),
        ("builtin:localX", None),
        ("", None),
        ("jina-v1-tiny", None),
        ("builtin:openai", None),
    ],
)
def test_only_a_builtin_local_name_maps_to_a_pinned_alias(name: str, alias: str | None) -> None:
    assert catalog.local_rerank_alias(name) == alias
    if not name.startswith("builtin:local"):
        # not a local name: nothing to refuse
        assert catalog.local_rerank_refusal(name, ("jina-v1-tiny",)) == ""


@pytest.mark.asyncio
async def test_a_namespace_row_holding_builtin_local_keeps_it_behind_the_gateway(
    monkeypatch: pytest.MonkeyPatch, gateway_required: None, installed: None
) -> None:
    class _Client:
        async def query_one(self, *_: Any, **__: Any) -> dict[str, str]:
            return {"rerank_endpoint": "builtin:local", "rerank_prompt_template": ""}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Client())
    assert await R.get_namespace_rerank_config("o", "n") == ("builtin:local", "")


@pytest.mark.parametrize(
    "setting", ["LOOM_CODE_SEARCH_RERANK_DEFAULT", "LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT"]
)
def test_a_search_default_fails_the_load_on_its_alias_not_on_a_missing_fastembed(
    not_installed: None, setting: str
) -> None:
    """The load checks the configuration alone: with fastembed missing, an alias that is not
    pinned or not listed still fails it and a listed one loads; the package is the server's
    check at boot (`boot.require_local_rerank_package`)."""
    field = setting.removeprefix("LOOM_").lower()
    with pytest.raises(ValidationError, match="unknown local reranker 'nope'"):
        Settings(_env_file=None, **{field: "builtin:local:nope"})  # type: ignore[call-arg]
    with pytest.raises(ValidationError, match="LOOM_LOCAL_RERANKERS lists jina-v1-tiny"):
        Settings(_env_file=None, **{field: "builtin:local:jina-v1-turbo"})  # type: ignore[call-arg]
    loaded = Settings(  # type: ignore[call-arg]
        _env_file=None,
        local_rerankers="jina-v1-tiny,jina-v1-turbo",
        **{field: "builtin:local:jina-v1-turbo"},
    )
    assert getattr(loaded, field) == "builtin:local:jina-v1-turbo"


def test_settings_with_builtin_local_defaults_load_without_fastembed(
    monkeypatch: pytest.MonkeyPatch, not_installed: None
) -> None:
    """A process that reads the settings, such as an operator's script run from a clone
    with no extras, loads them with either default naming builtin:local: fails when the
    load checks the package."""
    monkeypatch.setenv("LOOM_CODE_SEARCH_RERANK_DEFAULT", "builtin:local")
    monkeypatch.setenv("LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT", "builtin:local:jina-v1-tiny")
    loaded = Settings(_env_file=None)  # type: ignore[call-arg]
    assert loaded.code_search_rerank_default == "builtin:local"
    assert loaded.knowledge_search_rerank_default == "builtin:local:jina-v1-tiny"


@pytest.mark.parametrize(
    "setting", ["LOOM_CODE_SEARCH_RERANK_DEFAULT", "LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT"]
)
def test_the_server_refuses_to_start_with_a_builtin_local_default_and_no_fastembed(
    monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    """The boot step names the setting and the extra; with fastembed, or with no default
    naming builtin:local, it passes. Fails with the step not checking the package."""
    from server import boot

    monkeypatch.setattr(catalog, "fastembed_installed", lambda: False)
    boot.require_local_rerank_package()  # no default names builtin:local
    monkeypatch.setattr(settings, setting.removeprefix("LOOM_").lower(), "builtin:local")
    with pytest.raises(RuntimeError, match=f"refusing to start: {setting}=builtin:local: "):
        boot.require_local_rerank_package()
    with pytest.raises(RuntimeError, match="local-embedder extra"):
        boot.require_local_rerank_package()
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)
    boot.require_local_rerank_package()


def test_startup_refuses_a_builtin_local_default_with_no_fastembed(
    monkeypatch: pytest.MonkeyPatch, not_installed: None
) -> None:
    """The lifespan runs the boot step before it connects to anything, as the startup
    refusals in `test_web_exposure.py` do: fails with the step left out of
    `server.main.lifespan`."""
    from server import main

    monkeypatch.setenv("LOOM_INSTANCE_LABEL", "test")
    monkeypatch.setattr(settings, "knowledge_search_rerank_default", "builtin:local")

    def past_the_check(*_a: object, **_k: object) -> None:
        raise AssertionError("startup went past the rerank check")

    monkeypatch.setattr("server.core.object_store.require_client", past_the_check)
    monkeypatch.setattr(main.boot, "require_clickhouse_ready", past_the_check)

    async def start() -> None:
        async with main.lifespan(main.app):
            pass

    refusal = "refusing to start: LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT=builtin:local: .*fastembed"
    with pytest.raises(RuntimeError, match=refusal):
        asyncio.run(start())


def test_a_search_default_of_builtin_local_loads_behind_the_gateway(
    monkeypatch: pytest.MonkeyPatch, installed: None
) -> None:
    env = {
        "LOOM_INFERENCE_GATEWAY_REQUIRED": "true",
        "LOOM_INFERENCE_GATEWAY_HOSTS": "gateway.example",
        "LOOM_OPENAI_BASE_URL": "https://gateway.example/v1",
        "LOOM_ANTHROPIC_BASE_URL": "https://gateway.example",
        "LOOM_CODE_SEARCH_RERANK_DEFAULT": "builtin:local",
        "LOOM_KNOWLEDGE_SEARCH_RERANK_DEFAULT": "builtin:local",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    loaded = Settings(_env_file=None)  # type: ignore[call-arg]
    assert loaded.gateway_required_by()
    assert loaded.code_search_rerank_default == "builtin:local"
    assert loaded.knowledge_search_rerank_default == "builtin:local"


# ---- the rerank ----------------------------------------------------------------------


def _cands(*texts: str) -> list[R.RerankCandidate]:
    return [
        R.RerankCandidate(
            memory_key=f"k{i}",
            namespace="n",
            content_excerpt=t,
            memory_type="semantic",
            similarity=0.5,
        )
        for i, t in enumerate(texts)
    ]


class _StubCrossEncoder:
    """Stands in for fastembed's TextCrossEncoder: scores a passage by the number after
    its last space, a batch of `batch_size` at a time as fastembed runs them, reading a
    batch's passages as its first score is read; records each construction, call (with the
    passages read so far) and batch size. `hold` blocks an inference until
    it is set; `delay_s` makes each inference take that long; `fail` makes it raise;
    `clock` makes it answer batch by batch, advancing `clock` as a batch's first score is
    read, as fastembed runs it then: by `pair_s` for each pair, by `char_s` for each
    character of the batch's longest pair as `rate` counts them, for each pair, as fastembed
    pads a batch to its longest, and by `extra_s[i]` more for the run's pair `i`. Each is
    read once as the inference starts, so a thread that outlives its test reads none a
    later test sets."""

    made: list[dict[str, Any]] = []
    calls: list[tuple[str, list[str]]] = []
    batch_sizes: list[int] = []
    fail: BaseException | None = None
    hold: threading.Event | None = None
    delay_s = 0.0
    clock: ManualClock | None = None
    pair_s = 0.0
    char_s = 0.0
    extra_s: dict[int, float] = {}

    def __init__(
        self, model_name: str, specific_model_path: str, cache_dir: str, threads: int
    ) -> None:
        _StubCrossEncoder.made.append(
            {
                "model_name": model_name,
                "path": specific_model_path,
                "cache": cache_dir,
                "threads": threads,
            }
        )

    def rerank(self, query: str, documents: Iterable[str], batch_size: int = 64) -> Iterable[float]:
        hold, delay_s, fail, clock, pair_s, char_s, extra_s = (
            _StubCrossEncoder.hold,
            _StubCrossEncoder.delay_s,
            _StubCrossEncoder.fail,
            _StubCrossEncoder.clock,
            _StubCrossEncoder.pair_s,
            _StubCrossEncoder.char_s,
            dict(_StubCrossEncoder.extra_s),
        )
        read: list[str] = []
        _StubCrossEncoder.calls.append((query, read))
        _StubCrossEncoder.batch_sizes.append(batch_size)
        if hold is not None:
            hold.wait(5)
        time.sleep(delay_s)
        if fail is not None:
            raise fail
        return _batches(query, iter(documents), batch_size, read, clock, pair_s, char_s, extra_s)


def _batches(
    query: str,
    documents: Iterator[str],
    size: int,
    read: list[str],
    clock: ManualClock | None,
    pair_s: float,
    char_s: float,
    extra_s: dict[int, float],
) -> Iterator[float]:
    """The stub's scores of `documents`, each batch of `size` read into `read` as its first
    score is read; `clock`, when set, advanced then by the batch's time, as fastembed runs
    it: `pair_s` per pair and `char_s` per character of its longest pair, for each pair,
    and `extra_s[i]` for the run's pair `i`."""
    while batch := list(itertools.islice(documents, size)):
        first = len(read)
        read.extend(batch)
        if clock is not None:
            longest = max(len(query) + len(d) + local_rerank.PAIR_CHARS for d in batch)
            extra = sum(extra_s.get(i, 0.0) for i in range(first, len(read)))
            clock.advance(len(batch) * (pair_s + char_s * longest) + extra)
        for d in batch:
            yield float(d.rsplit(" ", 1)[-1])


def _handed(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The passages each inference is handed (`local_rerank.score`): the head it fits,
    of which the stub records only the ones read before the inference stops."""
    handed: list[list[str]] = []
    score = local_rerank.score

    def _spy(model: Any, query: str, passages: list[str], batch: int, until: Any = None) -> Any:
        handed.append(list(passages))
        return score(model, query, passages, batch, until)

    monkeypatch.setattr(local_rerank, "score", _spy)
    return handed


@pytest.fixture
def stub_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> type[_StubCrossEncoder]:
    """A stub `fastembed.rerank.cross_encoder` module, pinned files that need no fetch, and
    no reranker, slot or estimate kept from another test: a worker's tests share one event
    loop, and with it one `_Turns`."""
    _StubCrossEncoder.made, _StubCrossEncoder.calls = [], []
    _StubCrossEncoder.batch_sizes = []
    _StubCrossEncoder.fail, _StubCrossEncoder.hold = None, None
    _StubCrossEncoder.delay_s = 0.0
    _StubCrossEncoder.clock, _StubCrossEncoder.pair_s, _StubCrossEncoder.char_s = None, 0.0, 0.0
    _StubCrossEncoder.extra_s = {}
    root = types.ModuleType("fastembed")
    rerank_pkg = types.ModuleType("fastembed.rerank")
    cross = types.ModuleType("fastembed.rerank.cross_encoder")
    cross.TextCrossEncoder = _StubCrossEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", root)
    monkeypatch.setitem(sys.modules, "fastembed.rerank", rerank_pkg)
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", cross)
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)
    monkeypatch.setattr(
        local_models, "model_dir", lambda alias, family=None: tmp_path / "rerank" / alias
    )
    monkeypatch.setattr(local_rerank, "onnx_threads", lambda: 3)
    monkeypatch.setattr(local_rerank, "_RERANKERS", {})
    monkeypatch.setattr(local_rerank, "_TURNS", weakref.WeakKeyDictionary())
    monkeypatch.setattr(R, "_LOCAL_LOAD_FAILED_LOGGED", R.LogOnce())
    monkeypatch.setattr(R, "_LOCAL_UNSERVED_LOGGED", R.LogOnce())
    return _StubCrossEncoder


def _warned(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The messages caught at WARNING or above. A worker that imported `server.main`
    (`configure_logging`) keeps the root logger at INFO, so the load's INFO line is caught
    too."""
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


async def _loaded(alias: str = catalog.DEFAULT_LOCAL_RERANK_MODEL) -> None:
    """Start `alias`'s load, as a first rerank does, and wait for it to end."""
    reranker = local_rerank.reranker(alias)
    try:
        reranker.model()
    except local_rerank.Unready:
        pass
    assert reranker._loading is not None
    await asyncio.wait([reranker._loading])


# The event loops the callback-order cases run on: asyncio's, and uvloop, which a server
# process runs when `LOOM_UVICORN_LOOP` is `uvloop` or `auto`.
_LOOP_KINDS = ["asyncio", "uvloop"]


def _on_loop(kind: str, case: Callable[[], Coroutine[Any, Any, None]]) -> None:
    """Run `case` on a new event loop of `kind` (`_LOOP_KINDS`); skipped for uvloop where it
    is not installed."""
    factory: Callable[[], asyncio.AbstractEventLoop] = asyncio.new_event_loop
    if kind == "uvloop":
        factory = pytest.importorskip("uvloop").new_event_loop
    with asyncio.Runner(loop_factory=factory) as runner:
        runner.run(case())


# The wall clock as imported: some cases replace the loop's clock or `time.monotonic`.
_WALL = time.monotonic


async def _until(condition: Any, within_s: float = 5.0) -> None:
    """Yield to the loop until `condition()` holds (an inference thread appends its call),
    bounded by the wall clock, not the loop's, so a broken wait fails rather than hangs
    under a manual loop clock too."""
    give_up = _WALL() + within_s
    while not condition():  # an inference thread changes it
        if _WALL() > give_up:
            raise TimeoutError(f"the condition did not hold within {within_s} s")
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_wait_for_a_condition_fails_under_a_manual_loop_clock_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_until` gives up by the wall clock: with the loop's clock held still and
    `time.monotonic` replaced, as some cases do, a condition that never holds fails."""
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    monkeypatch.setattr(local_rerank.time, "monotonic", clock.monotonic)
    with pytest.raises(TimeoutError):
        await _until(lambda: False, within_s=0.05)


async def _answer[T](call: Awaitable[T], within_s: float = 5.0) -> T:
    """`call`'s answer or error, given up on after `within_s` of the wall clock (`_until`),
    where `asyncio.wait_for` would not end it: under a held loop clock no timer due later
    fires. A coroutine runs as a task in a copy of the caller's context: a note it adds to
    the caller's list (`degradations`) is the caller's to read, and a list it binds is not.
    A task handed in keeps the context it was made in."""
    task = asyncio.ensure_future(call)
    try:
        await _until(task.done, within_s)
    except TimeoutError:
        task.cancel()
        raise
    return task.result()


@pytest.mark.asyncio
async def test_an_answer_gives_up_on_a_call_left_waiting_and_passes_on_a_calls_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_answer` under a held loop clock: a call that never ends fails by the wall clock
    and its task ends cancelled, and a call's own error is the caller's."""
    _clock_held(monkeypatch)

    async def never() -> None:
        await asyncio.get_running_loop().create_future()

    async def refused() -> None:
        raise local_rerank.Busy("an alias")

    call = asyncio.ensure_future(never())
    answer = asyncio.ensure_future(_answer(call, within_s=0.05))
    await _until(answer.done)  # an `_answer` whose bound never fires fails here
    with pytest.raises(TimeoutError):
        answer.result()
    await _until(call.done)  # the cancellation reaches the call in a later step of the loop
    assert call.cancelled()
    with pytest.raises(local_rerank.Busy):
        await _answer(refused())


def _clock_held(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The loop's clock and the inference's (`_clock`) on one manual clock, which only the
    case moves: a head is fitted to the whole of the time the case states (`_Turns.fits`),
    whatever the machine takes between the call and the fit, and the inference runs all of
    that head (`score`). The clock starts at 1000 s, where a loop time and a duration
    differ. While it stays, no loop timer due later fires, so a sleep, a `wait_for` or a
    slot wait's slice longer than the loop clock's resolution does not end under it, and
    no test has a timeout of its own: a call that could be left waiting is bounded on the
    wall clock (`_answer`, `_until`)."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    return clock


def _within(timeout_s: float) -> dict[str, float]:
    """`LocalReranker.scores`' deadline, `timeout_s` from a rerank called now, and the
    time of that call."""
    now = asyncio.get_running_loop().time()
    return {"deadline": now + timeout_s, "since": now}


async def _local(cands: list[R.RerankCandidate], **kw: Any) -> list[R.RerankCandidate]:
    return await R.rerank(
        endpoint=kw.pop("endpoint", "builtin:local"),
        prompt_template="",
        query="q",
        candidates=cands,
        org=kw.pop("org", "o"),
        **kw,
    )


@pytest.mark.asyncio
async def test_candidates_come_back_by_score_with_ties_in_input_order(
    stub_model: type[_StubCrossEncoder], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    successes: list[str] = []
    monkeypatch.setattr(R.provider_health, "record_success", successes.append)
    await _loaded()
    out = await _local(_cands("low 0.1", "tie a 0.5", "high 2.0", "tie b 0.5"))
    assert [c.content_excerpt for c in out] == ["high 2.0", "tie a 0.5", "tie b 0.5", "low 0.1"]
    assert [c.rank_score for c in out] == [2.0, 0.5, 0.5, 0.1]  # each keeps its score
    assert successes == ["rerank:local"]
    # the default alias, from its pinned directory, on the process's share of the CPUs
    assert stub_model.made == [
        {
            "model_name": "jinaai/jina-reranker-v1-tiny-en",
            "path": str(tmp_path / "rerank" / "jina-v1-tiny"),
            "cache": str(tmp_path / "rerank" / "jina-v1-tiny"),
            "threads": 3,
        }
    ]


@pytest.mark.asyncio
async def test_while_the_model_loads_the_input_order_is_kept_at_once(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No search waits on a load: each keeps its order and says so, and the load goes on."""
    gate = threading.Event()

    def _slow_dir(alias: str, family: Any = None) -> Path:
        gate.wait(5)
        return tmp_path

    failures: list[str] = []
    monkeypatch.setattr(local_models, "model_dir", _slow_dir)
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    degradations.begin()
    cands = _cands("a 1", "b 2")
    for _ in range(2):
        out = await asyncio.wait_for(_local(cands, timeout_s=30), timeout=1)
        assert out is cands
    assert degradations.current() == ["rerank:local: input_order_kept (model loading)"]
    assert failures == [] and stub_model.made == []
    gate.set()
    await _loaded()
    assert [c.content_excerpt for c in await _local(cands)] == ["b 2", "a 1"]
    assert len(stub_model.made) == 1  # one load, shared


@pytest.mark.asyncio
async def test_only_the_inference_counts_as_provider_wait(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """Op budgets leave a reranker's call out (`budgets.loom_ms`): the inference is a
    provider wait, the wait for the slot is Loom time, and a search that keeps its order
    while the model loads waits on nothing."""
    from server.core import request_work

    cands = _cands("a 1", "b 2")

    async def _search() -> tuple[list[R.RerankCandidate], int, float]:
        request_work.begin()  # in this task's own context: one request each
        began = time.perf_counter()
        out = await _local(cands)
        return out, request_work.provider_wait_ms(), (time.perf_counter() - began) * 1000

    loading, waited, _ = await _search()
    assert loading is cands and waited == 0  # kept at once
    await _loaded()
    stub_model.delay_s = 0.15  # after the hold: each inference takes at least this
    stub_model.hold = threading.Event()
    try:
        first = asyncio.create_task(_search())
        second = asyncio.create_task(_search())
        await _until(lambda: len(stub_model.calls) == 1 and local_rerank._turns().seat is not None)
    finally:
        stub_model.hold.set()
    (out1, wait1, took1), (out2, wait2, took2) = await asyncio.gather(first, second)
    assert [c.content_excerpt for c in out1] == [c.content_excerpt for c in out2] == ["b 2", "a 1"]
    assert 150 <= wait1 <= took1
    assert 150 <= wait2 <= took2
    # The second waited at least the first's 150 ms sleep for the slot, which is no
    # provider wait.
    assert took2 - wait2 >= 150


@pytest.mark.asyncio
async def test_one_search_runs_one_waits_and_the_rest_keep_their_order_at_once(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _loaded()
    stub_model.hold = threading.Event()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    cands = _cands("a 1", "b 2")

    async def _search() -> tuple[list[R.RerankCandidate], list[str]]:
        degradations.begin()
        out = await _local(cands, timeout_s=5)
        return out, degradations.current()

    try:
        running = asyncio.create_task(_search())
        await _until(lambda: len(stub_model.calls) == 1)
        waiting = asyncio.create_task(_search())
        await _until(lambda: local_rerank._turns().seat is not None)
        for _ in range(3):
            # at once: nothing it awaits waits on the held inference
            out, notes = await asyncio.wait_for(_search(), timeout=5)
            assert out is cands and notes == ["rerank:local: input_order_kept (busy)"]
        assert len(stub_model.calls) == 1
    finally:
        stub_model.hold.set()
    for task in (running, waiting):
        out, notes = await task
        assert [c.content_excerpt for c in out] == ["b 2", "a 1"] and notes == []
    assert len(stub_model.calls) == 2
    assert failures == []


@pytest.mark.asyncio
async def test_the_rerank_keeps_the_order_for_an_alias_the_setting_does_not_list_and_never_loads(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rerank itself keeps the order for an alias LOOM_LOCAL_RERANKERS does not list,
    named in `degraded`, with no provider failure and no model loaded. A search drops a
    stored one earlier, in its config read (`test_a_stored_alias_this_install_cannot_*`)."""
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    assert is_rerank_choice("builtin:local:jina-v1-turbo")  # the stored row stays a reranker
    degradations.begin()
    cands = _cands("a 1", "b 2")
    for _ in range(2):
        assert await _local(cands, endpoint="builtin:local:jina-v1-turbo") is cands
    assert degradations.current() == [
        "rerank:local: input_order_kept (builtin:local:jina-v1-turbo is not served here:"
        " LOOM_LOCAL_RERANKERS lists jina-v1-tiny)"
    ]
    assert failures == [] and stub_model.made == [] and local_rerank._RERANKERS == {}


def test_a_live_knowledge_default_is_judged_without_the_package(not_installed: None) -> None:
    """`loom settings set` judges a change in its own process, which may lack the extra the
    servers have, so the live check, like the load, reads the configuration alone."""
    from server.core import settings_overrides

    assert (
        settings_overrides.check("knowledge_search_rerank_default", "builtin:local")
        == "builtin:local"
    )


def test_a_live_knowledge_default_this_install_cannot_run_is_refused(installed: None) -> None:
    """A live change is judged with the settings in force (`Settings.validated`), so a
    knowledge default never names an alias the setting does not list."""
    from server.core import settings_overrides
    from server.core.errors import ValidationError as Refused

    with pytest.raises(Refused, match="LOOM_LOCAL_RERANKERS lists jina-v1-tiny"):
        settings_overrides.check("knowledge_search_rerank_default", "builtin:local:jina-v1-turbo")
    assert (
        settings_overrides.check("knowledge_search_rerank_default", "builtin:local")
        == "builtin:local"
    )


@pytest.fixture
def in_memory_spans(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A private TracerProvider routed through `traced()`'s tracer name."""
    from opentelemetry import trace as _trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    real_get_tracer = _trace.get_tracer

    def _get_tracer(name: str, *a: Any, **kw: Any) -> Any:
        if name == "loom.handlers":
            return provider.get_tracer(name)
        return real_get_tracer(name, *a, **kw)

    monkeypatch.setattr(_trace, "get_tracer", _get_tracer)
    return exporter


@pytest.mark.asyncio
async def test_a_loading_or_busy_search_ends_its_span_without_an_error(
    stub_model: type[_StubCrossEncoder], in_memory_spans: Any
) -> None:
    from opentelemetry.trace import StatusCode

    cands = _cands("a 1", "b 2")
    assert await _local(cands) is cands  # loading
    await _loaded()
    stub_model.hold = threading.Event()
    try:
        running = asyncio.create_task(_local(cands, timeout_s=5))
        await _until(lambda: len(stub_model.calls) == 1)
        waiting = asyncio.create_task(_local(cands, timeout_s=5))
        await _until(lambda: local_rerank._turns().seat is not None)
        assert await _local(cands) is cands  # busy
    finally:
        stub_model.hold.set()
    await asyncio.gather(running, waiting)
    spans = [s for s in in_memory_spans.get_finished_spans() if s.name == "rerank.local"]
    assert len(spans) == 4
    assert all(s.status.status_code is not StatusCode.ERROR for s in spans)


@pytest.mark.asyncio
async def test_a_search_the_time_before_its_inference_leaves_too_little_ends_its_span_without_an_error(
    stub_model: type[_StubCrossEncoder], in_memory_spans: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search that starts no inference for want of the time spent before it (`Spent`)
    keeps its order inside the `rerank.local` span, which ends without an error, as a busy
    one does."""
    from opentelemetry.trace import StatusCode

    await _loaded()
    _spending_checks(monkeypatch, 0.9)
    # a pair takes 0.25 s: it fits the 0.95 s from the call to the deadline less
    # HANDOFF_S, not the 0.05 s the checks leave less it
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 0.25)
    cands = _cands("a 1", "b 2")
    degradations.begin()
    assert await _local(cands, timeout_s=1.0) is cands
    assert degradations.current() == [
        "rerank:local: input_order_kept (timeout spent before inference)"
    ]
    spans = [s for s in in_memory_spans.get_finished_spans() if s.name == "rerank.local"]
    assert len(spans) == 1 and spans[0].status.status_code is not StatusCode.ERROR


@pytest.mark.asyncio
async def test_a_failed_load_cools_down_logs_once_and_is_tried_again(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(local_rerank.time, "monotonic", clock.monotonic)
    attempts: list[int] = []

    def _offline(alias: str, family: Any = None) -> Path:
        attempts.append(1)
        if len(attempts) <= 2:
            raise OSError("no route to huggingface.co")
        return tmp_path

    failures: list[str] = []
    monkeypatch.setattr(local_models, "model_dir", _offline)
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    cands = _cands("a 1", "b 2")
    await _loaded()
    degradations.begin()
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        for _ in range(3):
            assert await _local(cands) is cands
    assert len(attempts) == 1  # not tried again within the cool-down
    assert [r.getMessage() for r in caplog.records].count(
        "builtin:local:jina-v1-tiny failed to load (OSError('no route to huggingface.co')); "
        "searches keep their input order and the load is tried again after 60 s"
    ) == 1
    assert any("rerank:local: input_order_kept" in n for n in degradations.current())
    assert failures and set(failures) == {"rerank:local"}  # a failed load counts as one
    clock.advance(local_rerank.LOAD_RETRY_S)
    await _loaded()  # tried again, fails again: logged no more
    assert len(attempts) == 2
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        assert await _local(cands) is cands
    assert sum("failed to load" in r.getMessage() for r in caplog.records) == 1
    clock.advance(local_rerank.LOAD_RETRY_S)
    await _loaded()
    assert [c.content_excerpt for c in await _local(cands)] == ["b 2", "a 1"]


@pytest.mark.asyncio
async def test_a_load_the_outbound_host_check_refused_marks_no_provider_failing(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`EgressRefused` is a setting to fix, never a provider's failure: searches keep their
    order naming it. The load is tried again after the cool-down, which is how a live
    allowlist change takes effect."""
    from server.core.errors import EgressRefused

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(local_rerank.time, "monotonic", clock.monotonic)
    attempts: list[int] = []

    def _refused(alias: str, family: Any = None) -> Path:
        attempts.append(1)
        if len(attempts) == 1:
            raise EgressRefused("huggingface.co is not an allowed outbound host")
        return tmp_path

    failures: list[str] = []
    monkeypatch.setattr(local_models, "model_dir", _refused)
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    cands = _cands("a 1", "b 2")
    await _loaded()
    degradations.begin()
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        for _ in range(2):
            assert await _local(cands) is cands
    assert degradations.current() == [
        "rerank:local: input_order_kept"
        " (EGRESS_REFUSED: huggingface.co is not an allowed outbound host)"
    ]
    assert failures == [] and len(attempts) == 1
    assert _warned(caplog) == [
        "builtin:local:jina-v1-tiny failed to load (EgressRefused('huggingface.co is not an allowed"
        " outbound host')); searches keep their input order and the load is tried again"
        " after 60 s"
    ]
    clock.advance(local_rerank.LOAD_RETRY_S)
    await _loaded()
    assert len(attempts) == 2
    assert [c.content_excerpt for c in await _local(cands)] == ["b 2", "a 1"]


@pytest.mark.asyncio
async def test_an_alias_loads_its_own_model_once_and_reads_excerpt_chars(
    stub_model: type[_StubCrossEncoder], serving_both: None
) -> None:
    await _loaded("jina-v1-turbo")
    cands = _cands("0.25abcd 1", "0.50ijkl 2")
    for _ in range(2):
        await _local(cands, endpoint="builtin:local:jina-v1-turbo", excerpt_chars=4)
    assert [m["model_name"] for m in stub_model.made] == ["jinaai/jina-reranker-v1-turbo-en"]
    assert stub_model.calls[0] == ("q", ["0.25", "0.50"])


@pytest.mark.asyncio
async def test_only_the_first_candidates_are_scored_and_the_rest_keep_their_order(
    stub_model: type[_StubCrossEncoder],
) -> None:
    await _loaded()
    top = LOCAL_RERANK_TOP
    cands = _cands(*[f"c{i} {i}" for i in range(top + 10)])
    out = await _local(cands)
    assert len(stub_model.calls[0][1]) == top
    assert [c.content_excerpt for c in out] == [
        *(f"c{i} {i}" for i in reversed(range(top))),
        *(f"c{i} {i}" for i in range(top, top + 10)),
    ]
    # the rest were not scored
    assert [c.rank_score for c in out[top:]] == [None] * 10


@pytest.mark.asyncio
async def test_an_inference_error_keeps_the_input_order_and_says_so(
    stub_model: type[_StubCrossEncoder], caplog: pytest.LogCaptureFixture
) -> None:
    await _loaded()
    stub_model.fail = RuntimeError("onnx went away")
    degradations.begin()
    cands = _cands("a 1", "b 2")
    with caplog.at_level(logging.WARNING):
        assert await _local(cands) is cands
    assert any(n.startswith("rerank:local: input_order_kept") for n in degradations.current())
    # its caller still waited: logged once, by the rerank
    assert _warned(caplog) == [
        "builtin:local rerank failed (RuntimeError('onnx went away')); falling back to input order"
    ]


@pytest.mark.asyncio
async def test_no_timeout_given_takes_the_memory_search_rerank_timeout(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """code.search names no timeout: an inference still ends the wait at the setting."""
    await _loaded()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 0.05)
    stub_model.hold = threading.Event()
    degradations.begin()
    cands = _cands("a 1", "b 2")
    try:
        out = await asyncio.wait_for(_local(cands), timeout=2)
    finally:
        stub_model.hold.set()
    assert out is cands
    assert any("rerank:local: input_order_kept" in n for n in degradations.current())


@pytest.mark.asyncio
async def test_one_inference_at_a_time_and_a_cut_one_keeps_the_slot_until_it_ends(
    stub_model: type[_StubCrossEncoder], caplog: pytest.LogCaptureFixture
) -> None:
    """A caller whose deadline passes stops waiting; its inference keeps the slot until
    its thread ends, and a caller cut while it waits for the slot never starts one."""
    await _loaded()
    stub_model.hold = threading.Event()
    cands = _cands("a 1", "b 2")
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        first = asyncio.create_task(_local(cands, timeout_s=0.05))  # cut mid-inference
        await _until(lambda: len(stub_model.calls) == 1)  # the thread runs on, held
        assert await first is cands
    assert "builtin:local rerank failed (TimeoutError())" in caplog.text
    second = await _local(cands, timeout_s=0.05)  # cut waiting for the slot
    assert second is cands and len(stub_model.calls) == 1
    stub_model.hold.set()
    stub_model.hold = None
    third = await _local(cands, timeout_s=5)  # takes the slot once the first thread ends
    assert [c.content_excerpt for c in third] == ["b 2", "a 1"]
    assert len(stub_model.calls) == 2


@pytest.mark.asyncio
async def test_an_inference_that_fails_after_its_caller_left_is_logged_once(
    stub_model: type[_StubCrossEncoder], caplog: pytest.LogCaptureFixture
) -> None:
    """The shield drops its own read of the inference when its caller leaves first, so the
    inference's done callback reads the error: one warning, and no "Task exception was
    never retrieved" when the task is collected."""
    await _loaded()
    stub_model.hold = threading.Event()
    stub_model.fail = RuntimeError("onnx failed")  # raised once the gate opens
    cands = _cands("a 1", "b 2")
    # no record of the caller's TimeoutError: through its traceback it would keep the
    # inference task, and so its unread error, alive past the test
    with caplog.at_level(logging.ERROR, logger=R.log.name):
        assert await _local(cands, timeout_s=0.05) is cands  # leaves mid-inference
    with caplog.at_level(logging.WARNING):
        stub_model.hold.set()
        await _until(lambda: not local_rerank._turns().slot.locked())
        for _ in range(3):
            await asyncio.sleep(0)
        gc.collect()
    messages = _warned(caplog)
    assert not [m for m in messages if "never retrieved" in m]
    assert messages == [
        "builtin:local:jina-v1-tiny inference failed after its caller left "
        "(RuntimeError('onnx failed'))"
    ]


@pytest.mark.parametrize(("threads", "batch"), [(1, 1), (6, 1), (7, 4)])
@pytest.mark.asyncio
async def test_the_batch_size_follows_the_threads_and_scores_keep_input_order(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    threads: int,
    batch: int,
) -> None:
    """fastembed pads a batch to its longest pair, so one passage dense in tokens makes
    every pair beside it cost as much: up to ONE_PAIR_MAX_THREADS the model gets batches of
    one pair, and on more threads batches of MANY_THREADS_BATCH. Either way the scores come
    back in input order."""
    monkeypatch.setattr(local_rerank, "onnx_threads", lambda: threads)
    await _loaded()
    reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
    assert await reranker.scores("q", ["a 3", "b 1", "c 2"], org="o", **_within(5)) == [
        3.0,
        1.0,
        2.0,
    ]
    assert stub_model.batch_sizes == [batch]


@pytest.mark.asyncio
async def test_a_short_inferences_rate_leaves_a_long_waiter_the_time_to_run(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pair costs about PAIR_CHARS characters' worth beyond its text, so the rate of one
    short passage over its text alone prices 30 long ones about 20 times too high, past a
    budget they fit in: with PAIR_CHARS counted, a long search that waits after a short one
    still runs. The short pair takes 0.05 s on a clock the loop and the inference share:
    its rate prices the 30 long pairs at under 6 s of the waiter's 30 s, and over its text
    alone would price them at over 100 s. The holder fails, so it records no rate of its
    own."""
    await _loaded()
    reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
    turns = local_rerank._turns()
    stub_model.clock, stub_model.pair_s = _clock_held(monkeypatch), 0.05
    await reranker.scores("q", ["a 1"], org="o", **_within(5))  # the short inference sets the rate
    stub_model.pair_s = 0.0
    stub_model.hold = threading.Event()
    stub_model.fail = RuntimeError("onnx failed")  # the holder's, raised once the gate opens
    holder = asyncio.create_task(reranker.scores("q", ["h 1"], org="o", **_within(30)))
    await _until(lambda: len(stub_model.calls) == 2)
    stub_model.fail = None
    long = [f"{'x' * 296} {i}" for i in range(30)]
    waiter = asyncio.create_task(reranker.scores("q", long, org="o", **_within(30)))
    await _until(lambda: turns.seat is not None)
    stub_model.hold.set()
    await _until(waiter.done)
    assert waiter.result() == [float(i) for i in range(30)]
    with pytest.raises(RuntimeError, match="onnx failed"):
        await holder
    assert len(stub_model.calls) == 3


@pytest.mark.asyncio
async def test_a_deadline_passed_waiting_for_the_slot_is_busy_not_a_failure(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Waiting for the slot is contention in this process: a search whose budget ends
    there keeps its order as busy, and `rerank:local` counts no provider failure."""
    await _loaded()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    stub_model.hold = threading.Event()
    cands = _cands("a 1", "b 2")
    try:
        running = asyncio.create_task(_local(cands, timeout_s=5))
        await _until(lambda: len(stub_model.calls) == 1)
        degradations.begin()
        assert await _local(cands, timeout_s=0.05) is cands  # waits, and its budget ends
        assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
        assert failures == [] and len(stub_model.calls) == 1
        assert local_rerank._turns().seat is None
    finally:
        stub_model.hold.set()
    assert [c.content_excerpt for c in await running] == ["b 2", "a 1"]


@pytest.mark.parametrize("loop_kind", _LOOP_KINDS)
def test_a_search_arriving_as_the_waiters_slice_ends_leaves_it_the_slot(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, loop_kind: str
) -> None:
    """A slice's end cancels the waiter's claim on the slot, so a release before the
    waiter resumes leaves the slot free with nobody woken. A search arriving then gets
    busy, and the waiter takes the slot rather than waiting behind that search too."""

    async def _case() -> None:
        await _loaded()
        # A slice of 0 queues its end on the loop as it starts: the steps below run in the
        # order they are queued, with no timer.
        monkeypatch.setattr(local_rerank, "_RECHECK_S", 0.0)
        reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
        turns = local_rerank._turns()
        loop = asyncio.get_running_loop()
        await turns.slot.acquire()  # the holder
        arrived: list[asyncio.Task[list[float]]] = []

        def release_then_arrive() -> None:
            # runs after the waiter's slice ended and before the waiter resumes
            turns.slot.release()
            arrived.append(
                asyncio.eager_task_factory(
                    loop, reranker.scores("q", ["n 1"], org="o", **_within(5))
                )
            )

        waiter = asyncio.eager_task_factory(
            loop, reranker.scores("q", ["w 1", "w 2"], org="o", **_within(5))
        )
        assert turns.seat is not None
        loop.call_soon(release_then_arrive)
        assert await waiter == [1.0, 2.0]
        with pytest.raises(local_rerank.Busy):
            await arrived[0]
        assert stub_model.calls == [("q", ["w 1", "w 2"])]

    _on_loop(loop_kind, _case)


async def _held_with_seat(
    reranker: local_rerank.LocalReranker, holder: str, seated: str
) -> tuple[asyncio.Task[list[float]], asyncio.Task[list[float]]]:
    """An inference of org `holder` held on the stub's gate, and a search of org `seated`
    waiting for the slot. The caller makes slices last 30 s (`_RECHECK_S`) or holds the
    loop's clock, so none ends during a test."""
    turns = local_rerank._turns()
    held = asyncio.create_task(reranker.scores("q", ["h 1"], org=holder, **_within(30)))
    await _until(lambda: len(_StubCrossEncoder.calls) == 1)
    waiting = asyncio.create_task(reranker.scores("q", ["s 1"], org=seated, **_within(30)))
    await _until(lambda: turns.seat is not None)
    assert (turns.holder, cast(Any, turns.seat).org) == (holder, seated)
    return held, waiting


@pytest.mark.parametrize("loop_kind", _LOOP_KINDS)
def test_a_search_from_another_org_takes_the_seat_from_the_slot_holders_org(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, loop_kind: str
) -> None:
    """While org a's inference holds the slot and another search of a waits, a search of
    org b takes the seat: a's waiter keeps its order as busy at once, not at the end of its
    slice, and b runs after a's inference. The seat is one, b's, throughout."""

    async def _case() -> None:
        await _loaded()
        monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
        reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
        turns = local_rerank._turns()
        stub_model.hold = threading.Event()
        try:
            held, same = await _held_with_seat(reranker, "a", "a")
            other = asyncio.create_task(reranker.scores("q", ["o 1"], org="b", **_within(30)))
            with pytest.raises(local_rerank.Busy):
                await asyncio.wait_for(same, 5)
            seat = turns.seat
            assert seat is not None and seat.org == "b" and not other.done()
            await asyncio.sleep(0)
            assert turns.seat is seat  # the displaced search left b's seat as it was
        finally:
            stub_model.hold.set()
        assert await held == [1.0] and await other == [1.0]
        assert [docs for _, docs in stub_model.calls] == [["h 1"], ["o 1"]]
        assert (turns.seat, turns.holder, turns.slot.locked()) == (None, None, False)

    _on_loop(loop_kind, _case)


@pytest.mark.asyncio
@pytest.mark.parametrize(("seated", "arriving"), [("b", "c"), ("b", "a"), ("a", "a")])
async def test_a_seat_is_taken_only_from_the_slot_holders_org_by_another_org(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    seated: str,
    arriving: str,
) -> None:
    """With org a's inference holding the slot, a seat held by another org is kept from a
    third org's search and from a's own, and a seat held by a from a's own: the arriving
    search keeps its order as busy at once and the seated one runs next."""
    await _loaded()
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
    turns = local_rerank._turns()
    stub_model.hold = threading.Event()
    try:
        held, waiting = await _held_with_seat(reranker, "a", seated)
        seat = turns.seat
        with pytest.raises(local_rerank.Busy):
            await asyncio.wait_for(reranker.scores("q", ["n 1"], org=arriving, **_within(30)), 5)
        assert turns.seat is seat and not waiting.done()
    finally:
        stub_model.hold.set()
    assert await held == [1.0] and await waiting == [1.0]
    assert [docs for _, docs in stub_model.calls] == [["h 1"], ["s 1"]]
    assert (turns.seat, turns.holder, turns.slot.locked()) == (None, None, False)


@pytest.mark.parametrize("loop_kind", _LOOP_KINDS)
@pytest.mark.parametrize("cancelled", ["displaced", "displacing"])
def test_a_cancelled_displaced_or_displacing_search_holds_no_slot_or_seat(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    cancelled: str,
    loop_kind: str,
) -> None:
    """The search whose seat was taken, cancelled before it resumes, leaves the seat to the
    one that took it; that one, cancelled while it waits, leaves the seat empty. Either way
    the slot is free once the held inference ends, and the next search takes it at once."""

    async def _case() -> None:
        await _loaded()
        monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
        reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
        turns = local_rerank._turns()
        loop = asyncio.get_running_loop()
        stub_model.hold = threading.Event()
        try:
            held, same = await _held_with_seat(reranker, "a", "a")
            # runs until it waits, so the seat is taken before the displaced search resumes
            other = asyncio.eager_task_factory(
                loop, reranker.scores("q", ["o 1"], org="b", **_within(30))
            )
            assert cast(Any, turns.seat).org == "b"
            if cancelled == "displaced":
                same.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await same
                assert cast(Any, turns.seat).org == "b"
            else:
                with pytest.raises(local_rerank.Busy):
                    await same
                other.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await other
                assert turns.seat is None
        finally:
            stub_model.hold.set()
        assert await held == [1.0]
        if cancelled == "displaced":
            assert await other == [1.0]
        assert (turns.seat, turns.holder, turns.slot.locked()) == (None, None, False)
        assert await asyncio.wait_for(reranker.scores("q", ["n 2"], org="c", **_within(5)), 1) == [
            2.0
        ]

    _on_loop(loop_kind, _case)


@pytest.mark.asyncio
@pytest.mark.parametrize("seated", ["a", None])
async def test_a_search_its_estimate_rules_out_takes_no_seat(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, seated: str | None
) -> None:
    """A search of org b whose budget is shorter than the alias's last inference here took
    for as much text keeps its order as busy at once: waiting would leave it less time
    still. It takes no seat, so org a's waiter keeps it and runs next, and an empty seat
    stays empty."""
    await _loaded()
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    stub_model.hold = threading.Event()
    try:
        if seated is None:
            held = asyncio.create_task(reranker.scores("q", ["h 1"], org="a", **_within(30)))
            await _until(lambda: len(stub_model.calls) == 1)
        else:
            held, waiting = await _held_with_seat(reranker, "a", seated)
        seat = turns.seat
        turns.rate[alias] = 0.01  # a pair of "o 1" against "q" takes about 1 s
        with pytest.raises(local_rerank.Busy):
            await asyncio.wait_for(reranker.scores("q", ["o 1"], org="b", **_within(0.5)), 0.1)
        assert turns.seat is seat
    finally:
        stub_model.hold.set()
    assert await held == [1.0]
    if seated is not None:
        assert await waiting == [1.0]


@pytest.mark.asyncio
async def test_a_search_that_could_not_run_after_the_running_inference_takes_no_seat(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search counts its time from when the running inference should end at the last
    rate: org a's inference should take 6 s, a's waiter needs 1 s of its 8, and org b's
    search, whose one pair needs 3 s of its 8, would be left 2 s once that inference ends.
    It keeps its order as busy at once and takes no seat, and a's waiter keeps the seat
    and runs. The loop's clock is held, so the three count from one time."""
    await _loaded()
    _clock_held(monkeypatch)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    pair = len("q") + len("x 1") + local_rerank.PAIR_CHARS
    turns.rate[alias] = 1.0 / pair  # a pair takes 1 s
    long = "o" * (3 * pair - len("q") - local_rerank.PAIR_CHARS - 2) + " 1"  # its pair: 3 s
    stub_model.hold = threading.Event()
    try:
        held = asyncio.create_task(
            reranker.scores("q", [f"h {i}" for i in range(6)], org="a", **_within(30))
        )
        await _until(lambda: len(stub_model.calls) == 1)
        waiting = asyncio.create_task(reranker.scores("q", ["s 1"], org="a", **_within(8)))
        await _until(lambda: turns.seat is not None)
        seat = turns.seat
        with pytest.raises(local_rerank.Busy):
            await _answer(reranker.scores("q", [long], org="b", **_within(8)))
        assert turns.seat is seat and seat is not None and not seat.displaced
    finally:
        stub_model.hold.set()
    assert await held == [float(i) for i in range(6)]
    await _until(waiting.done)
    assert waiting.result() == [1.0]


@pytest.mark.asyncio
async def test_a_search_of_the_holders_org_that_could_not_run_after_the_running_inference_takes_no_seat(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder's org is judged by the rate too, counted from when the running inference
    should end: org a's inference should take 6 s, and a's next search, with 8 s for a pair
    that takes 3 s, would be left 2 s once that inference ends. It keeps its order as busy
    at once and takes no seat, though its deadline falls after that end and the pair fits
    the 8 s counted from now. The loop's clock is held, so the two count from one time."""
    await _loaded()
    _clock_held(monkeypatch)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    pair = len("q") + len("x 1") + local_rerank.PAIR_CHARS
    turns.rate[alias] = 1.0 / pair  # a pair takes 1 s
    long = "s" * (3 * pair - len("q") - local_rerank.PAIR_CHARS - len(" 1")) + " 1"  # 3 s
    stub_model.hold = threading.Event()
    try:
        held = asyncio.create_task(
            reranker.scores("q", [f"h {i}" for i in range(6)], org="a", **_within(30))
        )
        await _until(lambda: len(stub_model.calls) == 1)
        with pytest.raises(local_rerank.Busy):
            await _answer(reranker.scores("q", [long], org="a", **_within(8)))
        assert turns.seat is None
    finally:
        stub_model.hold.set()
    assert await held == [float(i) for i in range(6)]


@pytest.mark.asyncio
async def test_a_search_arriving_after_the_running_inference_should_have_ended_counts_from_now(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inference can run past when its rate says it should end, and a search arriving
    after that end has only the time from now. On a manual loop clock, org a's two pairs at
    1 s a pair should end at 2 s and still run at 5 s, when a's next search arrives with 2 s
    for a pair that takes 3 s. Counted from that end it would have 5 s; it keeps its order
    as busy at once and takes no seat."""
    await _loaded()
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    pair = len("q") + len("x 1") + local_rerank.PAIR_CHARS
    turns.rate[alias] = 1.0 / pair  # a pair takes 1 s
    long = "s" * (3 * pair - len("q") - local_rerank.PAIR_CHARS - len(" 1")) + " 1"  # 3 s
    stub_model.hold = threading.Event()
    try:
        held = asyncio.create_task(reranker.scores("q", ["h 0", "h 1"], org="a", **_within(30)))
        await _until(lambda: len(stub_model.calls) == 1)
        assert turns.running_ends == pytest.approx(2.0)
        clock.advance(5.0)
        late = asyncio.create_task(reranker.scores("q", [long], org="a", **_within(2)))
        await _until(lambda: late.done() or turns.seat is not None)
        assert turns.seat is None
        with pytest.raises(local_rerank.Busy):
            await late
    finally:
        stub_model.hold.set()
    assert await held == [0.0, 1.0]


@pytest.mark.asyncio
async def test_a_search_of_another_org_whose_cut_comes_before_the_running_inference_ends_takes_no_seat(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another org's inference does not move a search's cut, so a search of another org than
    the holder's is judged on its wait's end too: org a's inference should take 6 s, and org
    b's search, with 30 s of rerank deadline but 1 s of cut, would be refused at its cut
    before that inference ends. It keeps its order as busy at once and takes no seat, and
    a's waiter keeps the seat and runs."""
    await _loaded()
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    pair = len("q") + len("x 1") + local_rerank.PAIR_CHARS
    turns.rate[alias] = 1.0 / pair  # a pair takes 1 s
    stub_model.hold = threading.Event()
    try:
        held = asyncio.create_task(
            reranker.scores("q", [f"h {i}" for i in range(6)], org="a", **_within(30))
        )
        await _until(lambda: len(stub_model.calls) == 1)
        waiting = asyncio.create_task(reranker.scores("q", ["s 1"], org="a", **_within(8)))
        await _until(lambda: turns.seat is not None)
        seat = turns.seat
        with cut_deadline.cut_by(lambda: 1.0), pytest.raises(local_rerank.Busy):
            await asyncio.wait_for(reranker.scores("q", ["o 1"], org="b", **_within(30)), 0.1)
        assert turns.seat is seat and seat is not None and not seat.displaced
    finally:
        stub_model.hold.set()
    assert await held == [float(i) for i in range(6)]
    assert await waiting == [1.0]


@pytest.mark.asyncio
async def test_a_search_whose_deadline_comes_before_the_running_inference_ends_takes_no_seat(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """A search whose deadline comes before the running inference should end keeps its order
    as busy at once and takes no seat, with no rate for its alias here too, as when the
    running inference is another alias's."""
    await _loaded()
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    pair = len("q") + len("x 1") + local_rerank.PAIR_CHARS
    turns.rate[alias] = 1.0 / pair  # a pair takes 1 s
    stub_model.hold = threading.Event()
    try:
        held = asyncio.create_task(
            reranker.scores("q", [f"h {i}" for i in range(6)], org="a", **_within(30))
        )
        await _until(lambda: len(stub_model.calls) == 1)
        del turns.rate[alias]  # the running inference should end in 6 s, at a rate now gone
        with pytest.raises(local_rerank.Busy):
            await asyncio.wait_for(reranker.scores("q", ["s 1"], org="a", **_within(2)), 0.1)
        assert turns.seat is None
    finally:
        stub_model.hold.set()
    assert await held == [float(i) for i in range(6)]


@pytest.mark.asyncio
async def test_a_search_is_judged_on_arrival_by_the_last_finished_inference_not_the_running_one(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """A search that finds the slot taken is judged at once by the rate of the alias's last
    finished inference here: the running one's is not known until it ends. So a search the
    running inference's rate would have let start after its wait still keeps its order as
    busy and takes no seat; the same search arriving once that rate is in waits and runs."""
    await _loaded()
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    long = "h" * 2000 + " 1"  # a long pair, so its inference's rate is low
    stub_model.hold = threading.Event()
    try:
        held = asyncio.create_task(reranker.scores("q", [long], org="a", **_within(30)))
        await _until(lambda: len(stub_model.calls) == 1)
        turns.rate[alias] = 0.1  # the inference before: "o 1" against "q" takes 10.4 s
        with pytest.raises(local_rerank.Busy):
            await asyncio.wait_for(reranker.scores("q", ["o 1"], org="b", **_within(5)), 0.1)
        assert turns.seat is None
    finally:
        stub_model.hold.set()
    assert await held == [1.0]
    assert turns.rate[alias] * (len("q") + len("o 1") + local_rerank.PAIR_CHARS) < 5
    stub_model.hold = threading.Event()
    try:
        held = asyncio.create_task(reranker.scores("q", [long], org="a", **_within(30)))
        await _until(lambda: len(stub_model.calls) == 2)
        waiting = asyncio.create_task(reranker.scores("q", ["o 1"], org="b", **_within(5)))
        await _until(lambda: turns.seat is not None)
    finally:
        stub_model.hold.set()
    assert await held == [1.0]
    assert await waiting == [1.0]


@pytest.mark.parametrize("loop_kind", _LOOP_KINDS)
def test_a_seat_taken_as_its_waiters_slice_ends_still_leaves_that_waiter_busy(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, loop_kind: str
) -> None:
    """A search of another org arriving after the seated waiter's slice ended, before the
    waiter resumes, takes the seat: the waiter reads that it lost it as it resumes and
    keeps its order as busy, and the newcomer runs once the slot is free."""

    async def _case() -> None:
        await _loaded()
        # A slice of 0 queues its end on the loop as it starts: the steps below run in the
        # order they are queued, with no timer.
        monkeypatch.setattr(local_rerank, "_RECHECK_S", 0.0)
        reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
        turns = local_rerank._turns()
        loop = asyncio.get_running_loop()
        await turns.slot.acquire()
        turns.holder = "a"
        arrived: list[asyncio.Task[list[float]]] = []

        def arrive() -> None:
            # runs after the waiter's slice ended and before the waiter resumes
            arrived.append(
                asyncio.eager_task_factory(
                    loop, reranker.scores("q", ["n 1"], org="b", **_within(5))
                )
            )

        waiter = asyncio.eager_task_factory(
            loop, reranker.scores("q", ["w 1"], org="a", **_within(5))
        )
        loop.call_soon(arrive)
        with pytest.raises(local_rerank.Busy):
            # well before its 5 s deadline, which would answer busy as well
            await asyncio.wait_for(waiter, 1)
        assert cast(Any, turns.seat).org == "b"
        turns.release()
        assert await arrived[0] == [1.0]
        assert stub_model.calls == [("q", ["n 1"])]

    _on_loop(loop_kind, _case)


@pytest.mark.parametrize("loop_kind", _LOOP_KINDS)
def test_a_waiter_woken_by_a_release_keeps_its_turn_from_another_org(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, loop_kind: str
) -> None:
    """A seat is taken only while an inference holds the slot: from a release until the
    waiter it woke runs, the slot is that waiter's and no org holds it, so a search of
    another org arriving then keeps its order as busy and the waiter runs."""

    async def _case() -> None:
        await _loaded()
        monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
        reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
        turns = local_rerank._turns()
        loop = asyncio.get_running_loop()
        await turns.slot.acquire()
        turns.holder = "a"
        waiter = asyncio.eager_task_factory(
            loop, reranker.scores("q", ["w 1"], org="a", **_within(5))
        )
        turns.release()  # wakes the waiter, which has not run since
        arrived = asyncio.eager_task_factory(
            loop, reranker.scores("q", ["n 1"], org="b", **_within(5))
        )
        assert await waiter == [1.0]
        with pytest.raises(local_rerank.Busy):
            await arrived
        assert stub_model.calls == [("q", ["w 1"])]

    _on_loop(loop_kind, _case)


@pytest.mark.parametrize("loop_kind", _LOOP_KINDS)
@pytest.mark.parametrize("release", ["with the displacement", "after it"])
def test_a_waiter_displaced_as_the_running_inference_ends_holds_nothing(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    release: str,
    loop_kind: str,
) -> None:
    """A search of another org can take the seat in the loop turn the running inference
    ends. Taking it queues the end of the displaced waiter's slice, so the waiter is
    cancelled before it resumes: with the release in the same callback it had won the slot,
    which its cancelled acquire hands on (`Semaphore.acquire`); with the release queued
    after, the slice's end has cancelled the waiter's acquire when the release runs, and the
    release passes it by. Either way it keeps its order as busy holding nothing, the
    displacing search runs, the slot ends free, and a later search takes it at once."""

    async def _case() -> None:
        await _loaded()
        monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
        reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
        turns = local_rerank._turns()
        loop = asyncio.get_running_loop()
        await turns.slot.acquire()  # the running inference, of org a
        turns.holder = "a"
        waiter = asyncio.eager_task_factory(
            loop, reranker.scores("q", ["w 1"], org="a", **_within(30))
        )
        displacing: list[asyncio.Task[list[float]]] = []
        # per queued acquire, the waiter's first: cancelled as the release runs, then woken
        noted: list[tuple[list[bool], list[bool]]] = []

        def release_noting() -> None:
            # No public signal says which acquire a release woke (`locked()` is True
            # whichever won), so this reads `_waiters`. That rests on asyncio's Semaphore
            # as of Python 3.12, which the image ships: `_wake_up_next` leaves the future it
            # woke in the queue, as a cancel leaves a cancelled one, until its acquire
            # removes it in its `finally`, which runs only once its task resumes.
            waiters = list(turns.slot._waiters or ())
            cancelled = [f.cancelled() for f in waiters]
            turns.release()
            noted.append((cancelled, [f.done() and not f.cancelled() for f in waiters]))

        def displace() -> None:
            search = reranker.scores("q", ["d 1"], org="b", **_within(30))
            displacing.append(asyncio.eager_task_factory(loop, search))
            if release == "with the displacement":
                release_noting()
            else:
                loop.call_soon(release_noting)

        loop.call_soon(displace)
        with pytest.raises(local_rerank.Busy):
            await waiter
        if release == "with the displacement":
            # the waiter's acquire, not yet cancelled, wins, and the displacing one waits
            assert noted == [([False, False], [True, False])]
        else:
            # The slice's end, queued before the release, has cancelled the waiter's
            # acquire, which stays queued until its task resumes; the release passes it by
            # and wakes the displacing search's.
            assert noted == [([True, False], [False, True])]
        assert await displacing[0] == [1.0]
        assert stub_model.calls == [("q", ["d 1"])]
        assert not turns.slot.locked() and turns.holder is None and turns.seat is None
        assert await asyncio.wait_for(reranker.scores("q", ["l 1"], org="c", **_within(5)), 5) == [
            1.0
        ]
        assert not turns.slot.locked()

    _on_loop(loop_kind, _case)


@pytest.mark.parametrize("loop_kind", _LOOP_KINDS)
def test_a_displacing_search_cancelled_before_the_waiter_resumes_leaves_the_slot_free(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, loop_kind: str
) -> None:
    """A search of another org takes the seat as the running inference ends and is
    cancelled, in the callback of the release that wakes the waiter it displaced, before
    that waiter resumes. The waiter's slice ends first, so it keeps its order as busy, and
    the turn it was woken for passes on (`Semaphore.acquire`) to nobody, as the cancelled
    search has left the queue: no inference runs, the slot ends free with no holder or
    seat, and a later search takes it at once."""

    async def _case() -> None:
        await _loaded()
        monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
        reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
        turns = local_rerank._turns()
        loop = asyncio.get_running_loop()
        await turns.slot.acquire()  # the running inference, of org a
        turns.holder = "a"
        waiter = asyncio.eager_task_factory(
            loop, reranker.scores("q", ["w 1"], org="a", **_within(30))
        )
        displacing: list[asyncio.Task[list[float]]] = []
        seated: list[str | None] = []
        handed: list[bool] = []

        def displace_cancel_release() -> None:
            search = reranker.scores("q", ["d 1"], org="b", **_within(30))
            displacing.append(asyncio.eager_task_factory(loop, search))
            seated.append(None if turns.seat is None else turns.seat.org)
            displacing[0].cancel()
            turns.release()  # wakes the displaced waiter, first in the slot's queue
            handed.append(turns.slot.locked())  # the turn is the waiter's now

        loop.call_soon(displace_cancel_release)
        with pytest.raises(local_rerank.Busy):
            await asyncio.wait_for(waiter, 1)
        with pytest.raises(asyncio.CancelledError):
            await displacing[0]
        assert seated == ["b"] and handed == [True] and stub_model.calls == []
        assert (turns.seat, turns.holder, turns.slot.locked()) == (None, None, False)
        assert await asyncio.wait_for(reranker.scores("q", ["l 1"], org="c", **_within(5)), 1) == [
            1.0
        ]
        assert stub_model.calls == [("q", ["l 1"])] and not turns.slot.locked()

    _on_loop(loop_kind, _case)


@pytest.mark.parametrize("loop_kind", _LOOP_KINDS)
def test_a_release_queued_before_another_orgs_search_leaves_the_waiter_its_turn(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, loop_kind: str
) -> None:
    """A release queued ahead of another org's search clears the holder before that search
    runs, so it takes no seat: it keeps its order as busy, and the waiter the release woke
    runs."""

    async def _case() -> None:
        await _loaded()
        monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
        reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
        turns = local_rerank._turns()
        loop = asyncio.get_running_loop()
        await turns.slot.acquire()  # the running inference, of org a
        turns.holder = "a"
        waiter = asyncio.eager_task_factory(
            loop, reranker.scores("q", ["w 1"], org="a", **_within(30))
        )
        arrived: list[asyncio.Task[list[float]]] = []
        loop.call_soon(turns.release)
        loop.call_soon(
            lambda: arrived.append(
                asyncio.eager_task_factory(
                    loop, reranker.scores("q", ["n 1"], org="b", **_within(30))
                )
            )
        )
        assert await waiter == [1.0]
        with pytest.raises(local_rerank.Busy):
            await arrived[0]
        assert stub_model.calls == [("q", ["w 1"])]
        assert not turns.slot.locked() and turns.seat is None

    _on_loop(loop_kind, _case)


@pytest.mark.asyncio
async def test_a_search_takes_its_turn_under_the_org_it_addresses_in_private_work_too(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rerank takes its turn under the org its caller passes, the one the search
    addresses, and a search over a namespace holding a source, which runs as private work
    (`private_work()`), counts as its own org too: while org a's inference runs, org a's
    waiter yields its seat to org b's search, both in private work, and keeps its fused
    order, named busy and counted as no provider failure."""
    from server.core.diagnostics import private_work

    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )

    async def _on(org: str) -> bool:
        return False

    monkeypatch.setattr(R.customer, "switched_off", _on)
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    await _loaded()
    turns = local_rerank._turns()
    stub_model.hold = threading.Event()
    held_cands, same_cands, other_cands = (
        _cands("h 1", "h 2"),
        _cands("s 1", "s 2"),
        _cands("o 1", "o 2"),
    )

    async def _same() -> tuple[list[R.RerankCandidate], list[str]]:
        degradations.begin()
        with private_work():
            return await _local(same_cands, timeout_s=30, org="a"), degradations.current()

    async def _other() -> list[R.RerankCandidate]:
        with private_work():
            return await _local(other_cands, timeout_s=30, org="b")

    try:
        held = asyncio.create_task(_local(held_cands, timeout_s=30, org="a"))
        await _until(lambda: len(stub_model.calls) == 1)
        assert turns.holder == "a"
        same = asyncio.create_task(_same())
        await _until(lambda: turns.seat is not None)
        assert turns.seat is not None and turns.seat.org == "a"
        other = asyncio.create_task(_other())
        kept, notes = await asyncio.wait_for(same, 5)
        assert kept is same_cands and notes == ["rerank:local: input_order_kept (busy)"]
        assert turns.seat is not None and turns.seat.org == "b"
    finally:
        stub_model.hold.set()
    assert [c.content_excerpt for c in await held] == ["h 2", "h 1"]
    assert [c.content_excerpt for c in await other] == ["o 2", "o 1"]
    assert failures == []


class _Cut:
    """A search.query deadline `seconds` from now, as `run_sections` waits on it."""

    def __init__(self, seconds: float) -> None:
        self.at = time.monotonic() + seconds

    def left(self) -> float:
        return self.at - time.monotonic()


class _RerankingSection:
    """A search.query section (`memory` unless named) whose run reranks `cands` with
    builtin:local under a rerank timeout past the section's deadline, as memory.search's
    and knowledge.search's do, for the org the search addresses (`org`)."""

    def __init__(
        self, cands: list[R.RerankCandidate], name: str = "memory", org: str = "o"
    ) -> None:
        self.cands = cands
        self.name = name
        self.org = org

    def applies(self, plan: Any) -> LegCoverage | None:
        return None

    async def run(self, plan: Any) -> sections.SectionResult:
        found = await _local(self.cands, timeout_s=5, org=self.org)
        return sections.SectionResult(
            self.name, found, LegCoverage(leg=self.name, state="searched")
        )


@pytest.mark.asyncio
async def test_a_search_query_section_waiting_for_the_slot_answers_busy_before_its_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """search.query cuts a section still running at its deadline, which counts Loom time,
    and the section then serves none of its hits. The wait for the slot is Loom time, so a
    section whose rerank waits behind another search's inference stops waiting
    CUT_RESERVE_S before the cut and answers with its fused order as busy."""
    await _loaded()
    cands = _cands("a 1", "b 2")
    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_RerankingSection(cands))
    stub_model.hold = threading.Event()
    holder = asyncio.create_task(_local(cands, timeout_s=5))  # its notes are its own
    await _until(lambda: len(stub_model.calls) == 1)
    degradations.begin()
    plan: Any = SimpleNamespace(org="acme", sections=frozenset({"memory"}), named=None)
    deadline = _Cut(local_rerank.CUT_RESERVE_S + 0.3)
    try:
        results = await sections.run_sections(plan, deadline)
        answered = time.monotonic()
    finally:
        stub_model.hold.set()
    assert [(r.leg.leg, r.leg.state) for r in results] == [("memory", "searched")]
    assert results[0].value is cands and answered < deadline.at
    assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
    assert len(stub_model.calls) == 1
    assert local_rerank._turns().seat is None
    assert [c.content_excerpt for c in await holder] == ["b 2", "a 1"]


@pytest.mark.asyncio
async def test_search_querys_memory_and_knowledge_sections_both_rerank(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """search.query runs its memory and knowledge sections at once, and both may rerank
    with builtin:local: the one that reaches the slot second waits for the first's
    inference and runs its own, which is why a search may wait at all."""
    await _loaded()
    memory, knowledge = _cands("a 1", "b 2"), _cands("c 3", "d 4")
    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_RerankingSection(memory, "memory"))
    sections.register_section(_RerankingSection(knowledge, "knowledge"))
    stub_model.hold = threading.Event()
    degradations.begin()
    plan: Any = SimpleNamespace(org="acme", sections=frozenset({"memory", "knowledge"}), named=None)
    run = asyncio.create_task(sections.run_sections(plan, _Cut(5)))
    try:
        # one section's inference holds the slot and the other waits for it
        await _until(lambda: len(stub_model.calls) == 1 and local_rerank._turns().seat is not None)
    finally:
        stub_model.hold.set()
    results = {r.name: r for r in await run}
    assert {n: r.leg.state for n, r in results.items()} == {
        "memory": "searched",
        "knowledge": "searched",
    }
    assert [c.content_excerpt for c in results["memory"].value] == ["b 2", "a 1"]
    assert [c.content_excerpt for c in results["knowledge"].value] == ["d 4", "c 3"]
    assert len(stub_model.calls) == 2 and degradations.current() == []


@pytest.mark.asyncio
async def test_a_search_query_section_another_org_displaces_answers_with_its_hits_as_busy(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Org a's search.query runs its memory and knowledge sections at once: one section's
    inference holds the slot and the other waits for it. Org b's search takes that wait,
    and a's waiting section answers with its hits in their fused order and the busy note,
    while a's other section reranks and b's search runs after it."""
    await _loaded()
    memory, knowledge = _cands("a 1", "b 2"), _cands("c 3", "d 4")
    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_RerankingSection(memory, "memory", org="a"))
    sections.register_section(_RerankingSection(knowledge, "knowledge", org="a"))
    turns = local_rerank._turns()
    other_cands = _cands("o 1", "o 2")

    async def _other() -> tuple[list[R.RerankCandidate], list[str]]:
        degradations.begin()
        return await _local(other_cands, timeout_s=5, org="b"), degradations.current()

    stub_model.hold = threading.Event()
    degradations.begin()
    plan: Any = SimpleNamespace(org="acme", sections=frozenset({"memory", "knowledge"}), named=None)
    run = asyncio.create_task(sections.run_sections(plan, _Cut(5)))
    try:
        await _until(lambda: len(stub_model.calls) == 1 and turns.seat is not None)
        assert turns.holder == "a" and cast(Any, turns.seat).org == "a"
        other = asyncio.create_task(_other())
        await _until(lambda: turns.seat is not None and turns.seat.org == "b")
    finally:
        stub_model.hold.set()
    results = {r.name: r for r in await run}
    held = "memory" if stub_model.calls[0][1] == ["a 1", "b 2"] else "knowledge"
    displaced = "knowledge" if held == "memory" else "memory"
    assert {n: r.leg.state for n, r in results.items()} == {
        "memory": "searched",
        "knowledge": "searched",
    }
    assert results[displaced].value is (knowledge if displaced == "knowledge" else memory)
    assert [c.content_excerpt for c in results[held].value] == (
        ["b 2", "a 1"] if held == "memory" else ["d 4", "c 3"]
    )
    assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
    out, notes = await other
    assert [c.content_excerpt for c in out] == ["o 2", "o 1"] and notes == []
    assert len(stub_model.calls) == 2


@pytest.mark.asyncio
async def test_a_waiting_section_reads_its_cut_again_as_the_other_sections_inference_moves_it(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The section deadline counts Loom time, and the inference a section waits for may be
    the other section's, a provider wait, which moves that deadline out as it runs: the
    waiting section reads its cut again as it waits, and still reranks after an inference
    that outlasts both the deadline and the wait's end as they stood when it began. The
    rate says that inference ends after the wait's end too, and the section, of the
    holder's org, is judged on arrival by its rerank deadline alone, not by its cut."""
    from server.observability import budgets
    from server.operations import registry  # loaded before the request's time starts

    assert "search.query" in registry.OPERATIONS_BY_NAME
    monkeypatch.setattr(settings, "latency_budget_multiplier", 1.0)
    await _loaded()
    memory, knowledge = _cands("a 1", "b 2"), _cands("c 3", "d 4")
    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_RerankingSection(memory, "memory"))
    sections.register_section(_RerankingSection(knowledge, "knowledge"))
    stub_model.hold = threading.Event()
    degradations.begin()
    plan: Any = SimpleNamespace(org="acme", sections=frozenset({"memory", "knowledge"}), named=None)
    # the deadline leaves the waiting section 0.3 s of wait at first
    first_left_s = local_rerank.CUT_RESERVE_S + 0.3
    budgets.get_overrides().set(
        "search.query", round((first_left_s + sections.SEARCH_RESERVE_S) * 1000)
    )
    # the rate says the first section's two pairs end 0.2 s after the section's deadline at
    # arrival, as the held inference does
    pair = len("q") + len("a 1") + local_rerank.PAIR_CHARS
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = (first_left_s + 0.2) / (
        2 * pair
    )
    try:
        with request_work.bind(request_work.RequestWork()):
            began = time.monotonic()
            run = asyncio.create_task(sections.run_sections(plan, sections.BudgetDeadline()))
            try:
                await _until(
                    lambda: len(stub_model.calls) == 1 and local_rerank._turns().seat is not None
                )
                await asyncio.sleep(first_left_s + 0.2)
            finally:
                stub_model.hold.set()
            results = {r.name: r for r in await run}
    finally:
        budgets.get_overrides().clear("search.query")
    assert time.monotonic() - began > first_left_s
    assert {n: r.leg.state for n, r in results.items()} == {
        "memory": "searched",
        "knowledge": "searched",
    }
    assert [c.content_excerpt for c in results["memory"].value] == ["b 2", "a 1"]
    assert [c.content_excerpt for c in results["knowledge"].value] == ["d 4", "c 3"]
    assert len(stub_model.calls) == 2 and degradations.current() == []


@pytest.mark.asyncio
async def test_a_search_that_finds_the_slot_free_runs_however_near_its_cut(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """Only a wait for the slot ends CUT_RESERVE_S before the caller's cut: the inference
    is a provider wait, during which the cut can move out (`BudgetDeadline`), so a free slot
    is taken with any time left."""
    await _loaded()
    with cut_deadline.cut_by(lambda: 0.01):
        reranked = await _local(_cands("a 1", "b 2"), timeout_s=5)
    assert [c.content_excerpt for c in reranked] == ["b 2", "a 1"]


@pytest.mark.asyncio
async def test_a_search_whose_cut_is_due_takes_no_free_slot(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """The caller cuts a task whose cut is due at its next check, so an inference started
    then would only hold the slot: the search keeps its order as busy and starts none, and
    the slot stays free."""
    await _loaded()
    cands = _cands("a 1", "b 2")
    degradations.begin()
    with cut_deadline.cut_by(lambda: 0.0):
        assert await _local(cands, timeout_s=5) is cands
    assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
    assert stub_model.calls == [] and not local_rerank._turns().slot.locked()


@pytest.mark.asyncio
async def test_a_waiter_left_less_time_than_the_last_inference_took_starts_none(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search that waited, holding the slot with less time left than the estimate, keeps
    its order as busy and starts no inference that would end past its deadline and hold
    the slot from the next search. No clock races: the holder is held on its gate, the
    estimate is set past any budget while the waiter waits, and the holder's inference
    fails, so it records no rate of its own."""
    await _loaded()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    stub_model.hold = threading.Event()
    stub_model.fail = RuntimeError("onnx failed")  # the holder's, raised once the gate opens
    cands = _cands("a 1", "b 2")
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    turns = local_rerank._turns()
    holder = asyncio.create_task(_local(cands, timeout_s=5))  # its notes are its own
    await _until(lambda: len(stub_model.calls) == 1)
    degradations.begin()
    waiter = asyncio.create_task(_local(cands, timeout_s=5))
    await _until(lambda: turns.seat is not None)
    turns.rate[alias] = 1e6  # seconds per character: past any budget
    stub_model.hold.set()
    assert await waiter is cands
    assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
    assert await holder is cands
    assert failures == ["rerank:local"]  # the holder's failed inference, not the waiter
    assert len(stub_model.calls) == 1
    assert not turns.slot.locked()
    assert turns.rate[alias] == 1e6  # a failed inference records no rate


def _pair_rate(passage: str, seconds: float) -> float:
    """The rate (`_Turns.rate`) at which a pair of `passage` against the query "q" takes
    `seconds`."""
    return seconds / (len("q") + len(passage) + local_rerank.PAIR_CHARS)


@pytest.mark.asyncio
async def test_a_search_that_finds_the_slot_free_scores_its_first_candidate_whatever_the_estimate(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing spent before the call, a search that finds the slot free scores at
    least its first candidate however long the estimate says it takes: refusing one past
    every budget would stop every inference, and with them the readings that would correct
    it."""
    await _loaded()
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    local_rerank._turns().rate[alias] = 1e6
    handed = _handed(monkeypatch)
    degradations.begin()
    out = await _local(_cands("a 1", "b 2"), timeout_s=5)
    assert handed == [["a 1"]]
    assert [c.content_excerpt for c in out] == ["a 1", "b 2"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 1 of 2 scored)"]
    assert local_rerank._turns().rate[alias] < 1e6  # read again from this one


@pytest.mark.asyncio
async def test_a_search_scores_the_head_its_estimate_fits_and_keeps_the_rest_in_order(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an estimate for the alias, a search scores the longest run of first candidates
    the estimate says ends within its rerank timeout, orders them by score and keeps the
    rest after them in input order. `degraded` says how many it scored, and the rerank
    counts as a success."""
    successes: list[str] = []
    monkeypatch.setattr(R.provider_health, "record_success", successes.append)
    await _loaded()
    _clock_held(monkeypatch)
    # two pairs take 4 s and three 6 s, so two fit a 5 s timeout
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 2.0)
    handed = _handed(monkeypatch)
    degradations.begin()
    out = await _local(_cands("a 1", "b 2", "c 3", "d 4"), timeout_s=5)
    assert handed == [["a 1", "b 2"]]
    assert [c.content_excerpt for c in out] == ["b 2", "a 1", "c 3", "d 4"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 2 of 4 scored)"]
    assert successes == ["rerank:local"]


@pytest.mark.asyncio
async def test_an_inference_slower_than_the_rate_keeps_the_scores_it_has_by_its_deadline(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head fits the last inference's rate, and a denser one runs slower: the inference
    stops between batches before one that would end past the deadline, and the search keeps
    the scores it has. The rate fits five of eight pairs in 5.5 s, and each pair takes 2 s
    on the inference's clock, so after the second the third would end at 6 s: two are
    scored and served before the rest, with no timeout and no provider failure. The loop
    reads the same clock, so the rate the run writes is its 4 s over those two pairs."""
    successes: list[str] = []
    failures: list[str] = []
    monkeypatch.setattr(R.provider_health, "record_success", successes.append)
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.pair_s = clock, 2.0
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    turns = local_rerank._turns()
    turns.rate[alias] = _pair_rate("a 1", 1.0)
    texts = ["a 1", "b 2", "c 3", "d 4", "e 5", "f 6", "g 7", "h 8"]
    handed = _handed(monkeypatch)
    degradations.begin()
    out = await _local(_cands(*texts), timeout_s=5.5)
    assert handed == [texts[:5]] and stub_model.calls == [("q", texts[:2])]
    assert [c.content_excerpt for c in out] == ["b 2", "a 1", *texts[2:]]
    assert degradations.current() == ["rerank:local: partly_reranked (first 2 of 8 scored)"]
    assert successes == ["rerank:local"] and failures == []
    assert not turns.slot.locked()
    assert turns.rate[alias] == _pair_rate("a 1", 2.0)  # 4 s over two pairs


def test_a_model_that_reads_past_its_batch_runs_to_the_end(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """fastembed reads a batch's passages as it runs the batch, so an inference stops
    between batches. A model that reads further may have run the later batches already,
    as here all three before its first score: the inference reads every score, since
    stopping would save no time and leave the rate reading the whole run's time against
    the scores kept, and the process warns once."""
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(local_rerank, "_read_ahead_warned", False)

    class _ReadsAhead:
        def rerank(self, query: str, documents: Iterable[str], batch_size: int) -> Iterator[float]:
            texts = list(documents)
            clock.advance(len(texts))  # 1 s a pair, all of them run now
            return iter([float(t.rsplit(" ", 1)[-1]) for t in texts])

    passages = ["a 1", "b 2", "c 3"]
    with caplog.at_level(logging.WARNING, logger=local_rerank.log.name):
        for _ in range(2):
            until = clock.t + 1.5
            assert local_rerank.score(_ReadsAhead(), "q", passages, 1, until) == [1.0, 2.0, 3.0]
    assert _warned(caplog) == [
        "builtin:local's fastembed read passages past the batch it scored; each inference runs"
        " every batch instead of stopping before one that would end past its end"
    ]


def test_a_model_that_starts_reading_one_batch_ahead_later_runs_on_from_there(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The read check runs at every batch, not only the first: a model that reads the next
    batch's passages before scoring the fourth, in batches of two at 1 s a pair, is still
    stopped before the third batch by a deadline at 5.5 s, and with one at 9.5 s, past
    which it would have stopped before the fifth, it reads every score and warns."""
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(local_rerank, "_read_ahead_warned", False)

    class _ReadsAheadFromTheFourth:
        def rerank(self, query: str, documents: Iterable[str], batch_size: int) -> Iterator[float]:
            passages = iter(documents)
            batch, n = list(itertools.islice(passages, batch_size)), 1
            while batch:
                ahead = list(itertools.islice(passages, batch_size)) if n >= 4 else None
                clock.advance(len(batch))  # 1 s a pair, run as its first score is read
                yield from (float(t.rsplit(" ", 1)[-1]) for t in batch)
                batch = ahead if ahead is not None else list(itertools.islice(passages, batch_size))
                n += 1

    passages = [f"{chr(97 + i)} {i}" for i in range(10)]
    with caplog.at_level(logging.WARNING, logger=local_rerank.log.name):
        start = clock.t
        assert local_rerank.score(_ReadsAheadFromTheFourth(), "q", passages, 2, start + 5.5) == [
            0.0,
            1.0,
            2.0,
            3.0,
        ]
        assert _warned(caplog) == []
        start = clock.t
        assert local_rerank.score(_ReadsAheadFromTheFourth(), "q", passages, 2, start + 9.5) == [
            float(i) for i in range(10)
        ]
    assert len(_warned(caplog)) == 1


def test_a_read_ahead_met_under_private_work_leaves_the_warning_to_a_public_call(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Under private work `public_log` drops the warning's line, so a read ahead met there
    spends nothing: the next public call that meets one logs the process's one warning."""
    from server.core.diagnostics import private_work

    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(local_rerank, "_read_ahead_warned", False)

    class _ReadsAhead:
        def rerank(self, query: str, documents: Iterable[str], batch_size: int) -> Iterator[float]:
            texts = list(documents)
            clock.advance(len(texts))  # 1 s a pair, all of them run now
            return iter([float(t.rsplit(" ", 1)[-1]) for t in texts])

    passages = ["a 1", "b 2", "c 3"]
    with caplog.at_level(logging.WARNING, logger=local_rerank.log.name):
        with private_work():
            local_rerank.score(_ReadsAhead(), "q", passages, 1, clock.t + 1.5)
        assert _warned(caplog) == []
        for _ in range(2):
            local_rerank.score(_ReadsAhead(), "q", passages, 1, clock.t + 1.5)
    assert len(_warned(caplog)) == 1


@pytest.mark.asyncio
async def test_a_model_that_reads_ahead_scores_every_candidate_and_rates_every_pair(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Through `LocalReranker.scores`, a model that reads every passage before its first
    score runs to its end. Its first pair takes 0.6 s, which prices the next past the 1 s
    deadline less HANDOFF_S, and the two after it 0.1 s each: the search gets a score for
    each of its three candidates, and the rate the run writes is its 0.8 s over all three
    pairs, not over the one a stopped run would keep."""
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(local_rerank, "_read_ahead_warned", False)
    took = iter([0.6, 0.1, 0.1])

    def _ahead(
        self: Any, query: str, documents: Iterable[str], batch_size: int = 64
    ) -> Iterator[float]:
        texts = list(documents)
        for text in texts:
            clock.advance(next(took))
            yield float(text.rsplit(" ", 1)[-1])

    monkeypatch.setattr(_StubCrossEncoder, "rerank", _ahead)
    passages = ["a 1", "b 2", "c 3"]
    reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
    with caplog.at_level(logging.WARNING, logger=local_rerank.log.name):
        assert await reranker.scores("q", passages, org="o", **_within(1.0)) == [1.0, 2.0, 3.0]
    turns = local_rerank._turns()
    await _until(lambda: not turns.slot.locked())
    heads = local_rerank._head_sizes("q", passages, local_rerank.batch_for(3))
    assert turns.rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] * heads[-1] == pytest.approx(0.8)
    assert len(_warned(caplog)) == 1


@pytest.mark.asyncio
async def test_an_inference_is_fitted_and_stopped_a_hand_off_before_its_deadline(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scores reach the waiting search some loop turns after the inference returns, and a
    deadline timer firing first throws them away, so an inference ends HANDOFF_S before its
    deadline. Each pair takes 1 s on a clock the loop and the inference share. With no rate
    yet, a search with 3 s and half the hand-off scores two of five, not a third that would
    end within the hand-off; that run's rate then fits two pairs of three, not three."""
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.pair_s = clock, 1.0
    budget = 3.0 + local_rerank.HANDOFF_S / 2
    handed = _handed(monkeypatch)
    degradations.begin()
    out = await _local(_cands("a 1", "b 2", "c 3", "d 4", "e 5"), timeout_s=budget)
    assert [c.content_excerpt for c in out] == ["b 2", "a 1", "c 3", "d 4", "e 5"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 2 of 5 scored)"]
    await _local(_cands("a 1", "b 2", "c 3"), timeout_s=budget)
    assert handed[1] == ["a 1", "b 2"]


@pytest.mark.asyncio
async def test_a_batch_that_overruns_the_deadline_times_out_and_the_run_stops_after_it(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A batch can run past every estimate: the search times out at its deadline and keeps
    its fused order, and the inference, which holds the slot until it ends, stops after
    that batch rather than running all 30. With no rate yet, each pair takes 1 s on a clock
    the loop and the inference share, and the second 4 s against a 3 s timeout: the run
    returns after the second pair, at 5 s, and frees the slot then."""
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.pair_s = clock, 1.0
    stub_model.extra_s = {1: 3.0}  # the second pair takes 4 s, past every estimate
    texts = [f"{chr(97 + i % 26)} {i}" for i in range(LOCAL_RERANK_TOP)]
    cands = _cands(*texts)
    degradations.begin()
    assert await _local(cands, timeout_s=3.0) is cands
    turns = local_rerank._turns()
    await _until(lambda: not turns.slot.locked())
    assert stub_model.calls == [("q", texts[:2])]
    assert clock.t == 5.0
    assert degradations.current() == ["rerank:local: input_order_kept (TimeoutError)"]


@pytest.mark.asyncio
async def test_the_head_is_fitted_to_the_reranks_deadline_not_a_moving_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A moving cut (`cut_deadline.cut_by`, a search.query section's) bounds the wait for the
    slot, not the inference: the request's provider waits meanwhile can move it out
    (`BudgetDeadline`). So the head is fitted to the rerank's own deadline: at 1 s a pair,
    a search with 5 s under a moving cut 2 s away scores the four pairs that end before
    its deadline, not the one that would end before the cut less CUT_RESERVE_S."""
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.pair_s = clock, 1.0
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 1.0)
    handed = _handed(monkeypatch)
    texts = ["a 1", "b 2", "c 3", "d 4", "e 5", "f 6"]
    degradations.begin()
    with cut_deadline.cut_by(lambda: 2.0):
        out = await _local(_cands(*texts), timeout_s=5.0)
    assert handed == [texts[:4]]
    assert [c.content_excerpt for c in out] == ["d 4", "c 3", "b 2", "a 1", "e 5", "f 6"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 4 of 6 scored)"]


@pytest.mark.asyncio
async def test_a_search_query_sections_head_is_fitted_to_the_reranks_deadline_not_its_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """search.query declares its sections' cut as one that moves (`run_sections`), so a
    section's rerank is fitted to its own deadline: at 1 s a pair, a section whose rerank
    has 5 s under a section deadline 2 s away is handed the four pairs that end before the
    rerank's deadline, not the one that would end before the cut less CUT_RESERVE_S."""
    await _loaded()
    clock = _clock_held(monkeypatch)
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 1.0)
    handed = _handed(monkeypatch)
    texts = ["a 1", "b 2", "c 3", "d 4", "e 5", "f 6"]
    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_RerankingSection(_cands(*texts)))
    degradations.begin()
    plan: Any = SimpleNamespace(org="acme", sections=frozenset({"memory"}), named=None)
    # the section's deadline counts on the held clock too, so it stays 2 s away
    ends = clock.monotonic() + 2.0
    deadline: Any = SimpleNamespace(left=lambda: ends - clock.monotonic())
    results = await sections.run_sections(plan, deadline)
    assert handed == [texts[:4]]
    assert [c.content_excerpt for c in results[0].value][:4] == ["d 4", "c 3", "b 2", "a 1"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 4 of 6 scored)"]


@pytest.mark.asyncio
async def test_the_head_is_fitted_to_a_fixed_cut_less_the_reserve(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fixed cut (`cut_deadline.cut_at`) does not move, so the head of a search that finds
    the slot free is fitted to it less CUT_RESERVE_S, the time the steps after the rerank
    keep before it: at 1 s a pair, a search with 5 s under a fixed cut 3.6 s away scores
    the three pairs that end by 3.1 s, not the four that end before its deadline. Only a
    request's own deadline makes a short head its budget's cut: this one is named
    `partly_reranked` in `degraded`, which keeps the answer out of caches."""
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.pair_s = clock, 1.0
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 1.0)
    handed = _handed(monkeypatch)
    texts = ["a 1", "b 2", "c 3", "d 4", "e 5", "f 6"]
    degradations.begin()
    with cut_deadline.cut_at(3.6):
        out = await _local(_cands(*texts), timeout_s=5.0)
    assert handed == [texts[:3]] and clock.t == 3.0
    assert [c.content_excerpt for c in out] == ["c 3", "b 2", "a 1", "d 4", "e 5", "f 6"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 3 of 6 scored)"]
    assert not degradations.keepable()


@pytest.mark.asyncio
async def test_an_inference_stops_before_a_fixed_cut_less_the_reserve(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An inference that runs slower than its rate stops before the end its head was fitted
    to (`score`), a fixed cut less CUT_RESERVE_S when that comes first: the rate says
    0.5 s a pair, so all six pairs fit the 3.1 s a fixed cut 3.6 s away leaves; each takes
    1 s, and the run stops after the third, at 3 s, not after the fourth, at 4 s, which
    its 5 s deadline alone would let run."""
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.pair_s = clock, 1.0
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 0.5)
    handed = _handed(monkeypatch)
    texts = ["a 1", "b 2", "c 3", "d 4", "e 5", "f 6"]
    degradations.begin()
    with cut_deadline.cut_at(3.6):
        out = await _local(_cands(*texts), timeout_s=5.0)
    assert handed == [texts] and stub_model.calls == [("q", texts[:3])] and clock.t == 3.0
    assert [c.content_excerpt for c in out] == ["c 3", "b 2", "a 1", "d 4", "e 5", "f 6"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 3 of 6 scored)"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fanout_ms", "deadline_ms", "spent_s", "unit_s", "ordered", "cut", "degraded"),
    [
        (4_000, 3_600, 0.0, 1.0, {"u0", "u1", "u2"}, ["rerank first 3 of 6 scored"], []),
        (4_000, 3_600, 2.0, 2.0, set(), ["rerank scored no candidate in the time left"], []),
        (
            3_600,
            6_000,
            0.0,
            1.0,
            {"u0", "u1", "u2"},
            [],
            ["rerank:local: partly_reranked (first 3 of 6 scored)"],
        ),
    ],
    ids=["deadline first, short head", "deadline first, none scored", "fan-out first"],
)
async def test_a_code_search_fan_out_member_names_what_its_request_or_its_fan_out_cut(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    fanout_ms: int,
    deadline_ms: int,
    spent_s: float,
    unit_s: float,
    ordered: set[str],
    cut: list[str],
    degraded: list[str],
) -> None:
    """A code.search over several namespaces declares its fan-out timeout as a fixed cut
    only when that ends before the request's `deadline_ms`; otherwise each member's own
    budget, what is left of the request's when its turn comes, carries that end
    (`search_fanout.run_all`). With 3.6 s of `deadline_ms` under a 4 s fan-out timeout, a
    member at 1 s a unit scores the three of six its budget fits, named in that budget's
    cut (`partial_reason`) and in no `degraded` entry, and a member whose checks take 2 s
    of it, with each unit priced at 2 s, scores none, named there too. With 6 s of
    `deadline_ms`, less than the 8 s rerank timeout, the 3.6 s fan-out timeout ends first,
    a deployment's cut: three of six fit it less CUT_RESERVE_S, named `partly_reranked`,
    with nothing in the budget's cut. Either answer is kept out of caches."""
    from server.code.app import search_fanout
    from server.code.app.search import rerank as code_rerank
    from server.code.domain import deadline as code_deadline
    from server.code.domain.units import CodeUnit

    await _loaded()
    clock = _spending_checks(monkeypatch, spent_s)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 8.0)
    monkeypatch.setattr(settings, "code_search_fanout_timeout_ms", fanout_ms)
    stub_model.clock, stub_model.pair_s = clock, 1.0
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(6)]
    excerpt = "p0.py \nbody 0"  # what each unit sends, digits aside (`_rerank_units`)
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate(excerpt, unit_s)
    plan = code_rerank._rerank_plan("builtin:local", units, {}, prose=False)
    budgets: list[Any] = []

    async def _single(sub: CodeSearchInput) -> Any:
        budgets.append(code_deadline.start(sub.deadline_ms))
        result = SimpleNamespace(budget=budgets[-1], score_explanation_extra="", pick_confidence="")
        return await code_rerank._rerank_stage(plan, "q", units, {}, result, org="a")

    inp = CodeSearchInput(org="a", namespace="n1", namespaces=["n1"], query="q")
    request = code_deadline.start(deadline_ms)
    degradations.begin()
    answered, lost = await asyncio.wait_for(
        search_fanout.run_all(
            inp,
            ["n1"],
            _single,
            timeout_ms=search_fanout.fanout_timeout_ms(request),
            request_budget=request,
        ),
        30,
    )
    assert lost == [] and answered["n1"][0][1] == ordered
    assert budgets[0].cut == cut and degradations.current() == degraded
    assert not degradations.keepable()


@pytest.mark.asyncio
async def test_a_code_search_fan_out_member_under_its_request_s_deadline_takes_no_seat_past_it(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fan-out member whose request's `deadline_ms`, 2.8 s, ends before the fan-out
    timeout runs under no declared cut, and its own deadline alone, what its budget
    leaves the rerank (`left_s`), judges it: org b's inference should end in 2 s and b's
    waiter is seated; org a's member, a pair that takes 2 s with 30 s of rerank timeout,
    would end past that deadline, so it keeps its order as busy at once, and b's waiter
    keeps the seat."""
    from server.code.app import search_fanout
    from server.code.domain import deadline as code_deadline

    await _loaded()
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    monkeypatch.setattr(settings, "code_search_fanout_timeout_ms", 4_000)
    reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
    turns = local_rerank._turns()
    pair = len("q") + len("x 1") + local_rerank.PAIR_CHARS
    turns.rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = 2.0 / pair  # a pair takes 2 s
    stub_model.hold = threading.Event()
    member = _cands("m 1", "m 2")
    cut: list[str] = []

    async def _single(sub: CodeSearchInput) -> Any:
        assert cut_deadline.fixed_at() == math.inf
        left_s = code_deadline.start(sub.deadline_ms).left_ms() / 1000.0
        return await _local(member, timeout_s=30, left_s=left_s, budget_cut=cut.append, org="a")

    inp = CodeSearchInput(org="a", namespace="n1", namespaces=["n1"], query="q")
    request = code_deadline.start(2_800)
    try:
        held, waiting = await _held_with_seat(reranker, "b", "b")
        degradations.begin()
        answered, dropped = await asyncio.wait_for(
            search_fanout.run_all(
                inp,
                ["n1"],
                _single,
                timeout_ms=search_fanout.fanout_timeout_ms(request),
                request_budget=request,
            ),
            5,
        )
        assert list(answered) == ["n1"] and answered["n1"][0] is member and dropped == []
        assert degradations.current() == ["rerank:local: input_order_kept (busy)"] and cut == []
        seat = turns.seat
        assert seat is not None and seat.org == "b" and not waiting.done()
    finally:
        stub_model.hold.set()
    assert await held == [1.0] and await waiting == [1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spent_s", "cut_s", "handed", "degraded"),
    [
        (1.0, 2.5, [], ["rerank:local: input_order_kept (cut spent before inference)"]),
        (0.0, 1.2, [["a 1"]], ["rerank:local: partly_reranked (first 1 of 2 scored)"]),
    ],
    ids=["checks took the time", "no pair from the call"],
)
async def test_a_search_under_a_fixed_cut_is_spent_only_for_the_time_its_checks_took(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    spent_s: float,
    cut_s: float,
    handed: list[list[str]],
    degraded: list[str],
) -> None:
    """A search that finds the slot free with no pair fitting what its fixed cut, less
    CUT_RESERVE_S, leaves starts none (`Spent`) when its first pair, started at its call,
    would have ended by then: at 1 s a pair, checks that take 1 s of a cut 2.5 s away
    leave it none, and it names the cut, not its timeout, as what they spent. A cut that
    leaves no pair even from the call, 1.2 s away, gets the one pair a free slot always
    runs, which keeps the rate current: the run writes its own, where refused, a rate
    slower than such cuts would never be measured again."""
    await _loaded()
    _spending_checks(monkeypatch, spent_s)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    turns = local_rerank._turns()
    before = turns.rate[alias] = _pair_rate("a 1", 1.0)
    ran = _handed(monkeypatch)
    cands = _cands("a 1", "b 2")
    degradations.begin()
    with cut_deadline.cut_at(cut_s):
        out = await _local(cands, timeout_s=5.0)
    assert ran == handed
    assert [c.content_excerpt for c in out] == ["a 1", "b 2"]
    assert degradations.current() == degraded
    if handed:
        # the stub scores at once: the run's own rate is far below the 1 s it replaces
        await _until(lambda: turns.rate[alias] < before / 10)
    else:
        assert turns.rate[alias] == before


@pytest.mark.asyncio
async def test_a_code_search_fan_out_member_that_finds_the_slot_free_answers_before_its_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fan-out member's rerank that finds the slot free is fitted to the fan-out's deadline
    less CUT_RESERVE_S, not to its own rerank deadline alone (`search_fanout.run_all`): at
    1 s a pair, a member with 30 s to its rerank deadline under a 3.6 s fan-out scores
    three pairs and answers at 3 s. Fitted to its deadline, it would run six pairs, to
    6 s, and the fan-out would drop it at 3.6 s with no rerank at all."""
    from server.code.app import search_fanout

    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.pair_s = clock, 1.0
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 1.0)
    handed = _handed(monkeypatch)
    texts = ["a 1", "b 2", "c 3", "d 4", "e 5", "f 6"]

    async def _single(sub: CodeSearchInput) -> Any:
        return await _local(_cands(*texts), timeout_s=30, org="a")

    inp = CodeSearchInput(org="a", namespace="n1", namespaces=["n1"], query="q")
    degradations.begin()
    answered, dropped = await asyncio.wait_for(
        search_fanout.run_all(inp, ["n1"], _single, timeout_ms=3600), 30
    )
    assert dropped == [] and handed == [texts[:3]] and clock.t == 3.0
    out = answered["n1"][0]
    assert [c.content_excerpt for c in out] == ["c 3", "b 2", "a 1", "d 4", "e 5", "f 6"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 3 of 6 scored)"]


@pytest.mark.asyncio
async def test_an_inference_prices_its_next_batch_by_its_characters(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long passage after short ones takes longer than any batch before it: the run
    prices the next batch by its characters at the slowest seconds per character so far.
    Two short pairs take 1.04 s each and the long one 3.93 s, so with 5 s the run stops
    before it, where a per-pair price from the slowest batch so far (1.04 s) would have
    let it run to 6.01 s."""
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.char_s = clock, 0.01
    long = "x" * 290 + " 3"  # within the 300 characters of an excerpt a pair reads
    degradations.begin()
    out = await _local(_cands("a 1", "b 2", long), timeout_s=5.0)
    assert [c.content_excerpt for c in out] == ["b 2", "a 1", long]
    assert degradations.current() == ["rerank:local: partly_reranked (first 2 of 3 scored)"]


_LONG = "x" * 290 + " 9"  # its pair: 393 characters as `rate` counts them
_FULL = "y" * 298 + " 8"  # an excerpt's 300 characters: its pair 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("texts", "budget", "degraded"),
    [
        (
            ["a 1", "b 2", "c 3", "d 4", "e 5", "f 6", "g 7", _LONG],
            1.6,
            ["rerank:local: partly_reranked (first 4 of 8 scored)"],
        ),
        ([_LONG, "b 2", "c 3", "d 4", _FULL, _FULL, _FULL, _FULL], 3.35, []),
    ],
    ids=["next batch", "batches run"],
)
async def test_a_batch_is_judged_and_counted_at_its_padded_size(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    texts: list[str],
    budget: float,
    degraded: list[str],
) -> None:
    """fastembed pads a batch to its longest pair, so on more than ONE_PAIR_MAX_THREADS
    threads, in batches of four, a run judges its next batch at its padded size and counts
    its seconds per character over the padded sizes of the batches it ran, as the rate it
    leaves does. A character takes 1 ms. Four short pairs take 0.42 s and four beside a long
    one 1.57 s: with 1.6 s the run stops before them, where their text alone (0.71 s) would
    let it run past its deadline. A long pair beside three short ones takes 1.57 s and four
    excerpts 1.6 s: with 3.35 s the run scores all eight, where the first batch's text
    alone would make a character 2.2 ms and stop it."""
    monkeypatch.setattr(local_rerank, "onnx_threads", lambda: 8)
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.char_s = clock, 0.001
    degradations.begin()
    await _local(_cands(*texts), timeout_s=budget)
    assert stub_model.batch_sizes == [local_rerank.MANY_THREADS_BATCH]
    assert degradations.current() == degraded
    rate = local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL]
    assert rate == pytest.approx(0.001)


@pytest.mark.asyncio
async def test_a_head_ending_mid_batch_is_priced_and_run_at_its_own_padding(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """In batches of four, a head that ends mid-batch pads its last batch to its own longest
    pair, not to the pairs past it, and the run judges a short last batch by its pairs. At
    1 ms a padded character, with six short pairs before two long ones and 0.7 s, the rate
    fits six (0.62 s), where the long pairs' padding would price the fifth and sixth at
    0.79 s and fit four. The run's first four take 0.42 s and its last two 0.21 s, so it
    scores them, where a whole batch's 0.42 s would stop it at four."""
    monkeypatch.setattr(local_rerank, "onnx_threads", lambda: 8)
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.char_s = clock, 0.001
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    turns = local_rerank._turns()
    turns.rate[alias] = 0.001
    texts = ["a 1", "b 2", "c 3", "d 4", "e 5", "f 6", _LONG, _LONG]
    handed = _handed(monkeypatch)
    degradations.begin()
    await _local(_cands(*texts), timeout_s=0.7)
    # handed six, not eight cut to six by the stop, and the run reads all six
    assert handed == [texts[:6]] and stub_model.calls == [("q", texts[:6])]
    assert degradations.current() == ["rerank:local: partly_reranked (first 6 of 8 scored)"]
    assert turns.rate[alias] == pytest.approx(0.001)


@pytest.mark.asyncio
@pytest.mark.parametrize(("threads", "budget"), [(3, 1.2), (8, 2.1)], ids=["one", "eight"])
async def test_a_long_pair_first_prices_only_its_own_batch(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    threads: int,
    budget: float,
) -> None:
    """A run judges its next batch by its padded characters at the slowest batch's seconds
    per character, so a long pair before short ones prices only its own batch. At 1 ms a
    padded character, with the rate the same, a long pair (393) and seven short ones (104
    each) fit 1.2 s one at a time (1.121 s) and 2.1 s in batches of four (1.988 s), and the
    run scores all eight; priced at the long pair's seconds per pair, the short ones after
    it would stop the run at five, or at four in batches of four."""
    monkeypatch.setattr(local_rerank, "onnx_threads", lambda: threads)
    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    stub_model.clock, stub_model.char_s = clock, 0.001
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    turns = local_rerank._turns()
    turns.rate[alias] = 0.001
    texts = [_LONG, "a 1", "b 2", "c 3", "d 4", "e 5", "f 6", "g 7"]
    handed = _handed(monkeypatch)
    degradations.begin()
    out = await _local(_cands(*texts), timeout_s=budget)
    assert handed == [texts] and stub_model.calls == [("q", texts)]
    assert [c.content_excerpt for c in out][0] == _LONG
    assert degradations.current() == []
    assert turns.rate[alias] == pytest.approx(0.001)


def test_a_batch_slow_for_its_size_prices_the_batches_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch that runs slow for its size, as on a busier CPU, prices every batch after
    it, not only the next: of five pairs of one size, one at a time, the second takes 3 s
    where the others take 1 s, with a stop time of 7.4 s. After the third, at 5 s, the
    next pair is still priced at 3 s and would end at 8 s, so the run stops at three;
    priced at the latest batch's 1 s it would score all five, and at the run's average,
    1.67 s, four."""
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)

    class _SecondSlow:
        def rerank(self, query: str, documents: Iterable[str], batch_size: int) -> Iterator[float]:
            for i, text in enumerate(documents):
                clock.advance(3.0 if i == 1 else 1.0)  # run as its score is read
                yield float(text.rsplit(" ", 1)[-1])

    passages = ["a 1", "b 2", "c 3", "d 4", "e 5"]
    assert local_rerank.score(_SecondSlow(), "q", passages, 1, 7.4) == [1.0, 2.0, 3.0]
    assert clock.t == 5.0


@pytest.mark.asyncio
async def test_a_partly_reranked_search_records_what_it_scored_on_its_span(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, in_memory_spans: Any
) -> None:
    """The `rerank.local` span records the candidates the search sent and those it scored:
    at 2 s a pair, the two of four that fit a 5 s timeout."""
    await _loaded()
    _clock_held(monkeypatch)
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 2.0)
    await _local(_cands("a 1", "b 2", "c 3", "d 4"), timeout_s=5)
    (span,) = [s for s in in_memory_spans.get_finished_spans() if s.name == "rerank.local"]
    assert span.attributes is not None
    assert (span.attributes["candidates"], span.attributes["scored"]) == (4, 2)


@pytest.mark.asyncio
async def test_a_search_of_another_org_takes_the_seat_for_the_head_that_fits_after_the_running_one(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search that finds the slot taken takes the seat when its head fits after the
    running inference, not only all of it: org a's inference of six 1 s pairs should end
    in 6 s, and org b's search of three, with 8.1 s, fits two after it. It takes the seat
    from a's waiter, which keeps its order as busy, and scores two. The end then counted is
    that of b's two: org c's search, with 3.5 s, fits one pair after them, and none after
    all three. The loop's clock moves only when the test moves it."""
    await _loaded()
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    turns.rate[alias] = _pair_rate("x 1", 1.0)
    handed = _handed(monkeypatch)
    first, second = threading.Event(), threading.Event()
    stub_model.hold = first
    try:
        held = asyncio.create_task(
            reranker.scores("q", [f"h {i}" for i in range(6)], org="a", **_within(30))
        )
        await _until(lambda: len(stub_model.calls) == 1)
        waiting = asyncio.create_task(reranker.scores("q", ["s 1"], org="a", **_within(8)))
        await _until(lambda: turns.seat is not None)
        other = asyncio.create_task(
            reranker.scores("q", ["o 1", "o 2", "o 3"], org="b", **_within(8.1))
        )
        await asyncio.sleep(0)  # up to its wait, or its refusal
        assert turns.seat is not None and turns.seat.org == "b"
        with pytest.raises(local_rerank.Busy):
            await waiting
        stub_model.hold = second
        clock.advance(6.0)
        first.set()
        assert await held == [float(i) for i in range(6)]
        await _until(lambda: len(stub_model.calls) == 2)
        third = asyncio.create_task(reranker.scores("q", ["c 1"], org="c", **_within(3.5)))
        await asyncio.sleep(0)
        assert turns.seat is not None and turns.seat.org == "c"
    finally:
        first.set()
        second.set()
    assert await other == [1.0, 2.0]
    assert await third == [1.0]
    assert handed[1:] == [["o 1", "o 2"], ["c 1"]]


@pytest.mark.asyncio
async def test_the_running_inference_should_end_after_its_head_not_after_every_pair(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search counts from the end of the head the running inference scores: a holder
    whose rate fits two of its four 2 s pairs in 5 s should end in 4 s, so a one-pair search
    of another org with 7 s fits after it and takes the seat, where all four would end
    8 s away, past its deadline."""
    await _loaded()
    _clock_held(monkeypatch)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    turns.rate[alias] = _pair_rate("x 1", 2.0)
    handed = _handed(monkeypatch)
    stub_model.hold = threading.Event()
    try:
        held = asyncio.create_task(
            reranker.scores("q", ["h 1", "h 2", "h 3", "h 4"], org="a", **_within(5))
        )
        await _until(lambda: len(stub_model.calls) == 1)
        assert handed == [["h 1", "h 2"]]
        waiting = asyncio.create_task(reranker.scores("q", ["o 1"], org="b", **_within(7)))
        await asyncio.sleep(0)  # up to its wait, or its refusal
        assert turns.seat is not None and turns.seat.org == "b"
    finally:
        stub_model.hold.set()
    assert await held == [1.0, 2.0]
    await _until(waiting.done)
    assert waiting.result() == [1.0]


@pytest.mark.asyncio
async def test_a_search_that_waited_scores_the_head_that_fits_the_time_it_has_left(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head is fitted as the search takes the slot, to the time it has left then: a
    search that waited 3 s of its 5 s scores the one candidate that fits the 2 s left,
    where all three would have fitted its 5 s. The loop's clock moves only when the test
    moves it, and the holder's inference fails, so it records no rate of its own."""
    await _loaded()
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    turns = local_rerank._turns()
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    handed = _handed(monkeypatch)
    stub_model.hold = threading.Event()
    stub_model.fail = RuntimeError("onnx failed")  # the holder's, raised once the gate opens
    holder = asyncio.create_task(_local(_cands("h 1", "h 2"), timeout_s=30))
    await _until(lambda: len(stub_model.calls) == 1)
    stub_model.fail = None
    degradations.begin()
    waiter = asyncio.create_task(_local(_cands("a 1", "b 2", "c 3"), timeout_s=5))
    await _until(lambda: turns.seat is not None)
    turns.rate[alias] = _pair_rate("a 1", 1.5)  # one pair fits 2 s, two do not
    clock.advance(3.0)
    stub_model.hold.set()
    out = await waiter
    assert handed[1] == ["a 1"]
    assert [c.content_excerpt for c in out] == ["a 1", "b 2", "c 3"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 1 of 3 scored)"]
    await holder


@pytest.mark.asyncio
async def test_a_search_that_waited_stops_its_inference_by_the_time_it_has_left(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop counts from the deadline too, not from the call: a search that waited 3 s of
    its 8 s is fitted four pairs at the last rate's 1 s a pair, and each takes 2 s on a
    clock the loop and the inference share. With 5 s left the run stops after two, at
    7 s, where a third would end at 9 s, past its deadline, and the search serves the two
    it scored. The holder's inference fails, so it records no rate of its own."""
    await _loaded()
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    turns = local_rerank._turns()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    handed = _handed(monkeypatch)
    stub_model.hold = threading.Event()
    stub_model.fail = RuntimeError("onnx failed")  # the holder's, raised once the gate opens
    holder = asyncio.create_task(_local(_cands("h 1", "h 2"), timeout_s=30))
    await _until(lambda: len(stub_model.calls) == 1)
    stub_model.fail = None
    stub_model.clock, stub_model.pair_s = clock, 2.0
    texts = ["a 1", "b 2", "c 3", "d 4", "e 5"]
    degradations.begin()
    waiter = asyncio.create_task(_local(_cands(*texts), timeout_s=8))
    await _until(lambda: turns.seat is not None)
    turns.rate[alias] = _pair_rate("a 1", 1.0)
    clock.advance(3.0)
    stub_model.hold.set()
    out = await waiter
    assert handed[1] == texts[:4] and stub_model.calls[1] == ("q", texts[:2])
    assert [c.content_excerpt for c in out] == ["b 2", "a 1", "c 3", "d 4", "e 5"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 2 of 5 scored)"]
    assert clock.t == 7.0
    await holder


@pytest.mark.asyncio
async def test_a_waiter_is_fitted_by_the_rate_the_inference_it_waited_for_wrote(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiter's head is fitted once it holds the slot, by the rate the inference it waited
    for wrote as it ended, not the one it was seated by. At 1 s a pair, the holder's two
    pairs should end at 2 s and a search with 8 s fits all five after them, so it takes the
    seat. The holder's pairs take 2 s each on a clock the loop and the inference share, so
    it ends at 4 s and writes 2 s a pair, and the waiter is handed the one pair that fits
    the 3.95 s left, where the rate it was seated by would hand it three."""
    await _loaded()
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    turns = local_rerank._turns()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    turns.rate[alias] = _pair_rate("a 1", 1.0)
    stub_model.clock, stub_model.pair_s = clock, 2.0
    stub_model.hold = threading.Event()
    handed = _handed(monkeypatch)
    holder = asyncio.create_task(_local(_cands("g 1", "h 2"), timeout_s=30))
    await _until(lambda: len(stub_model.calls) == 1)
    texts = ["a 1", "b 2", "c 3", "d 4", "e 5"]
    degradations.begin()
    waiter = asyncio.create_task(_local(_cands(*texts), timeout_s=8))
    await _until(lambda: turns.seat is not None)
    stub_model.hold.set()
    await holder
    assert turns.rate[alias] == pytest.approx(_pair_rate("a 1", 2.0))
    await waiter
    assert handed == [["g 1", "h 2"], texts[:1]]
    assert degradations.current() == ["rerank:local: partly_reranked (first 1 of 5 scored)"]
    assert clock.t == 6.0


@pytest.mark.asyncio
async def test_a_long_query_reaches_the_model_cut(stub_model: type[_StubCrossEncoder]) -> None:
    """A pair is tokenized whole before its 512-token cut, so the query is cut first."""
    await _loaded()
    out = await R.rerank(
        endpoint="builtin:local",
        prompt_template="",
        query="q" * 1_000_000,
        candidates=_cands("a 1", "b 2"),
        org="o",
    )
    assert [c.content_excerpt for c in out] == ["b 2", "a 1"]
    ((query, _),) = stub_model.calls
    assert query == "q" * local_rerank.QUERY_CHARS


@pytest.mark.asyncio
async def test_each_event_loop_counts_its_own_waiter(stub_model: type[_StubCrossEncoder]) -> None:
    """A search waiting on another loop's slot does not make this loop's searches busy."""
    await _loaded()
    stub_model.hold = threading.Event()
    cands = _cands("a 1", "b 2")
    queued = threading.Event()

    async def _busy_there() -> None:
        running = asyncio.create_task(_local(cands, timeout_s=10))
        await _until(lambda: len(stub_model.calls) == 1)
        waiting = asyncio.create_task(_local(cands, timeout_s=10))
        await _until(lambda: local_rerank._turns().seat is not None)
        queued.set()
        await asyncio.gather(running, waiting)

    other = threading.Thread(target=asyncio.run, args=(_busy_there(),))
    other.start()
    try:
        await _until(queued.is_set)
        assert local_rerank._turns().seat is None
        degradations.begin()
        here = asyncio.create_task(_local(cands, timeout_s=10))
        await _until(lambda: len(stub_model.calls) == 2)  # this loop's slot was free
    finally:
        stub_model.hold.set()
    assert [c.content_excerpt for c in await here] == ["b 2", "a 1"]
    assert degradations.current() == []
    other.join(10)
    assert not other.is_alive() and len(stub_model.calls) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [[1.0], [1.0, 2.0, 3.0]], ids=["fewer", "more"])
async def test_a_score_count_that_does_not_match_keeps_the_input_order(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: list[float],
) -> None:
    """A model answering another count than the passages it was given fails the inference:
    a shorter answer is not read as a head, nor a longer one as the scores of the
    passages. The model reads a passage for each score while any are left, as the library
    reads a batch before it scores it."""

    def _counted(
        self: Any, query: str, documents: Iterable[str], batch_size: int = 64
    ) -> Iterator[float]:
        passages = iter(documents)
        for s in answer:
            next(passages, None)
            yield s

    await _loaded()
    monkeypatch.setattr(_StubCrossEncoder, "rerank", _counted)
    cands = _cands("a 1", "b 2")
    with caplog.at_level(logging.WARNING):
        assert await _local(cands) is cands
    assert _warned(caplog) == [
        f"builtin:local rerank failed (ScoreCount('{len(answer)} scores for 2 passages')); "
        "falling back to input order"
    ]


def test_a_run_that_can_stop_refuses_more_scores_than_passages_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run that can stop checks at each batch's end that it has no more scores than the
    passages it has read. A model answering two scores for each pair, each a second after
    the one before, would otherwise stop at 2 s, where a next pair priced at 1 s would end
    past 2.5 s, and hand back two scores for the one passage it read, served as a head of
    two whose rate counts two pairs."""
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)

    class _TwoPerPair:
        def rerank(self, query: str, documents: Iterable[str], batch_size: int) -> Iterator[float]:
            for text in documents:
                for _ in range(2):
                    clock.advance(1.0)
                    yield float(text.rsplit(" ", 1)[-1])

    with pytest.raises(local_rerank.ScoreCount, match=r"^2 scores for 1 passages$"):
        local_rerank.score(_TwoPerPair(), "q", ["a 1", "b 2", "c 3"], 1, 2.5)


@pytest.mark.asyncio
async def test_more_scores_than_passages_read_keep_the_order_as_an_inference_error(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A model that answers a score before reading its passage fails the run at the first
    batch end where it could stop (`ScoreCount`), through `scores` to the rerank: the
    search keeps its order and names it in `degraded`, counted as a provider failure as
    any inference error is, and the slot is free again. Not checked there, the run would
    end with as many scores as passages and serve them."""
    await _loaded()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )

    def _unread(
        self: Any, query: str, documents: Iterable[str], batch_size: int = 64
    ) -> Iterator[float]:
        yield 1.0  # before it reads a passage
        yield from (float(text.rsplit(" ", 1)[-1]) for text in list(documents)[1:])

    monkeypatch.setattr(_StubCrossEncoder, "rerank", _unread)
    cands = _cands("a 1", "b 2")
    degradations.begin()
    with caplog.at_level(logging.WARNING):
        assert await _local(cands) is cands
    assert degradations.current() == ["rerank:local: input_order_kept (ScoreCount)"]
    assert failures == ["rerank:local"]
    assert _warned(caplog) == [
        "builtin:local rerank failed (ScoreCount('1 scores for 0 passages')); "
        "falling back to input order"
    ]
    await _until(lambda: not local_rerank._turns().slot.locked())


@pytest.mark.asyncio
async def test_without_fastembed_each_search_names_the_missing_package(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """On an install without fastembed the rerank itself keeps the order on each call,
    the first included, and names the package, with no load started, no provider failure
    and one log line."""
    for name in ("fastembed", "fastembed.rerank", "fastembed.rerank.cross_encoder"):
        monkeypatch.setitem(sys.modules, name, None)  # find_spec and an import both miss it
    monkeypatch.setattr(local_rerank, "_RERANKERS", {})
    monkeypatch.setattr(R, "_LOCAL_UNSERVED_LOGGED", R.LogOnce())
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    cands = _cands("a 1", "b 2")
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        for _ in range(2):
            degradations.begin()
            assert await _local(cands) is cands
            assert degradations.current() == [
                "rerank:local: input_order_kept (builtin:local needs the fastembed package,"
                " which this install lacks: install the server with the local-embedder extra)"
            ]
    assert local_rerank._RERANKERS == {} and failures == []
    assert caplog.text.count("needs the fastembed package") == 1


@pytest.mark.asyncio
async def test_an_llm_free_read_keeps_the_local_reranker(
    stub_model: type[_StubCrossEncoder],
) -> None:
    from server.core import llm_free
    from server.knowledge.app import knowledge_search as ks

    await _loaded()
    token = llm_free._read.set(True)
    try:
        out = await _local(_cands("a 1", "b 2"))
        assert [c.content_excerpt for c in out] == ["b 2", "a 1"]
        request = KnowledgeSearchInput(org="o", namespace="n", query="q", rerank="builtin:local")
        assert ks._rerank_endpoint(request) == "builtin:local"
    finally:
        llm_free._read.reset(token)


@pytest.mark.asyncio
async def test_a_switched_off_org_is_refused_not_kept_in_order(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.llm.customer import ModelCallsDisabled

    async def _off() -> Any:
        raise ModelCallsDisabled("model calls are switched off for org 'o'")

    monkeypatch.setattr(R.customer, "require", _off)
    with pytest.raises(ModelCallsDisabled):
        await _local(_cands("a 1", "b 2"))
    assert stub_model.calls == [] and stub_model.made == []


def _spending_checks(monkeypatch: pytest.MonkeyPatch, spent_s: float) -> ManualClock:
    """A manual loop clock, and checks before the inference that spend `spent_s` of it."""
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)

    async def _slow_checks() -> None:
        clock.advance(spent_s)

    monkeypatch.setattr(R.customer, "require", _slow_checks)
    return clock


@pytest.mark.asyncio
@pytest.mark.parametrize("own_deadline", [False, True], ids=["memory.search", "own deadline"])
async def test_a_search_whose_checks_spend_its_rerank_timeout_starts_no_inference(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, own_deadline: bool
) -> None:
    """The checks before the inference count against the rerank timeout, and when they
    spend it no inference starts, which would hold the slot for scores nobody reads: the
    search keeps its order as a partial result, with no provider failure, since no
    provider was waited on, whether the timeout is memory search's or its caller's."""
    await _loaded()
    _spending_checks(monkeypatch, 2.0)
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    degradations.begin()
    out = await _local(_cands("a 1", "b 2"), timeout_s=1.0, own_deadline=own_deadline)
    assert [c.content_excerpt for c in out] == ["a 1", "b 2"]
    assert stub_model.calls == [] and failures == []
    assert not local_rerank._turns().slot.locked()
    assert degradations.current() == [
        "rerank:local: input_order_kept (timeout spent before inference)"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("own_deadline", [False, True], ids=["memory.search", "own deadline"])
async def test_a_free_slot_starts_no_inference_the_checks_leave_too_little_of_a_timeout_it_fits(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, own_deadline: bool
) -> None:
    """A free slot scores at least the first candidate whatever the estimate unless the
    time the checks before the inference spent is what leaves none fitting: the alias's
    rate fits the first in the time from the call to the deadline, here the whole rerank
    timeout, but none in what the checks left. Started, it would be cut for that time
    alone, a provider failure in memory search, and hold the slot for scores nobody
    reads, so the search keeps its order as for a timeout the checks spent, and never
    takes the slot."""
    await _loaded()
    _spending_checks(monkeypatch, 0.9)
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    turns = local_rerank._turns()
    taken: list[None] = []
    acquire = turns.slot.acquire

    async def _counted() -> bool:
        taken.append(None)
        return await acquire()

    monkeypatch.setattr(turns.slot, "acquire", _counted)
    texts = ("a 1", "b 2")
    # a pair takes 0.25 s: it fits the 0.95 s from the call to the deadline less
    # HANDOFF_S, not the 0.05 s the checks leave less it
    turns.rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 0.25)
    degradations.begin()
    out = await _local(_cands(*texts), timeout_s=1.0, own_deadline=own_deadline)
    assert [c.content_excerpt for c in out] == list(texts)
    assert stub_model.calls == [] and failures == [] and taken == []
    assert degradations.current() == [
        "rerank:local: input_order_kept (timeout spent before inference)"
    ]


@pytest.mark.asyncio
async def test_a_free_slot_scores_the_head_that_fits_what_the_checks_left(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checks' time refuses a free slot only when it leaves no candidate fitting: with
    some fitting what is left, the search scores those, though the whole timeout would fit
    every one, and names the head it scored."""
    await _loaded()
    _spending_checks(monkeypatch, 0.5)
    # a pair takes 0.2 s: two fit the 0.45 s left before the hand-off, all three the 0.95 s
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 0.2)
    handed = _handed(monkeypatch)
    degradations.begin()
    out = await _local(_cands("a 1", "b 2", "c 3"), timeout_s=1.0)
    assert handed == [["a 1", "b 2"]]
    assert [c.content_excerpt for c in out] == ["b 2", "a 1", "c 3"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 2 of 3 scored)"]


@pytest.mark.asyncio
async def test_a_free_slot_starts_no_inference_whose_first_pair_fits_exactly_the_whole_timeout(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first pair the rate prices at exactly the configured timeout less HANDOFF_S fits
    it, so with half of the timeout spent before the call, leaving it none, the search
    starts no inference. Each pair counts 128 characters, so the rate and the estimate are
    exact in binary."""
    await _loaded()
    _spending_checks(monkeypatch, 0.5)
    texts = ("a" * 25 + " 1", "b" * 25 + " 2")
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate(
        texts[0], 1.0 - local_rerank.HANDOFF_S
    )
    degradations.begin()
    out = await _local(_cands(*texts), timeout_s=1.0)
    assert [c.content_excerpt for c in out] == list(texts)
    assert stub_model.calls == []
    assert degradations.current() == [
        "rerank:local: input_order_kept (timeout spent before inference)"
    ]


@pytest.mark.asyncio
async def test_a_free_slot_scores_a_first_pair_that_fits_the_whole_timeout_only_without_the_hand_off(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first pair is judged against the configured timeout less HANDOFF_S, as `fits`
    judges the head: one priced at 0.98 s of a 1 s timeout ends past that, so the model is
    slower than the timeout whatever the checks spent, and with none fitting the 0.45 s
    they leave the search still scores its first candidate."""
    await _loaded()
    _spending_checks(monkeypatch, 0.5)
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 0.98)
    handed = _handed(monkeypatch)
    degradations.begin()
    out = await _local(_cands("a 1", "b 2"), timeout_s=1.0)
    assert handed == [["a 1"]]
    assert [c.content_excerpt for c in out] == ["a 1", "b 2"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 1 of 2 scored)"]


@pytest.mark.asyncio
async def test_a_free_slot_starts_an_inference_estimated_past_the_whole_timeout(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An estimate for the first candidate past the whole rerank timeout says the model is
    slower than the timeout whatever the checks spent: the search scores its first
    candidate on the free slot all the same, and memory search counts the cut as a
    provider failure."""
    await _loaded()
    clock = _spending_checks(monkeypatch, 0.9)
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    texts = ("a 1", "b 2")
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("a 1", 2.0)
    handed = _handed(monkeypatch)
    stub_model.hold = threading.Event()
    cands = _cands(*texts)
    degradations.begin()
    search = asyncio.create_task(_local(cands, timeout_s=1.0))
    await _until(lambda: len(stub_model.calls) == 1)
    clock.advance(0.1)  # the timeout ends during the inference
    assert await search is cands
    assert handed == [["a 1"]]
    assert failures == ["rerank:local"]
    assert degradations.current() == ["rerank:local: input_order_kept (TimeoutError)"]
    stub_model.hold.set()
    await _until(lambda: not local_rerank._turns().slot.locked())


# ---- the searches ---------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", ["load", "inference"])
async def test_code_search_keeps_its_fused_order_within_the_bound(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    slow: str,
) -> None:
    """code.search's rerank names no timeout and runs with no request budget by default."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    gate = threading.Event()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 0.1)
    if slow == "load":
        monkeypatch.setattr(
            local_models, "model_dir", lambda alias, family=None: gate.wait(5) and tmp_path
        )
    else:
        await _loaded()
        stub_model.hold = gate
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(3)]
    try:
        out, ordered = await asyncio.wait_for(
            code_rerank._rerank_units("builtin:local", "q", units, org="o"), timeout=2
        )
    finally:
        gate.set()
        await _loaded()  # the loader's write to `made` lands in this test, not a later one
    assert ordered == 0 and out == units
    assert len(stub_model.made) == 1


def _doc_hits(n: int) -> list[Any]:
    from server.knowledge.app.knowledge_search import _SearchHit

    return [
        _SearchHit(
            source_uri=f"d{i}.md",
            chunk_idx=0,
            content=f"text {i}",
            tags=[],
            distance=0.5,
            similarity=0.5,
            namespace="n",
        )
        for i in range(n)
    ]


@pytest.mark.asyncio
async def test_code_search_deadline_cuts_a_wait_for_the_slot_as_a_stage(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A code.search `deadline_ms` that ends before the rerank timeout cuts a search
    waiting for the slot as it cuts any stage: named in the budget's cut, not as busy,
    and the seat is free again."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.deadline import Budget
    from server.code.domain.units import CodeUnit

    await _loaded()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 30.0)
    monkeypatch.setattr(code_rerank, "_RERANK_MIN_MS", 0)
    stub_model.hold = threading.Event()
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(3)]
    try:
        running = asyncio.create_task(_local(_cands("a 1", "b 2"), timeout_s=5))
        await _until(lambda: len(stub_model.calls) == 1)
        degradations.begin()
        budget = Budget(ms=code_rerank._PAGE_RESERVE_MS + 50)
        result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
        plan = ("builtin:local", 50, 300, None)
        ranked, ordered = await asyncio.wait_for(
            code_rerank._rerank_stage(plan, "q", units, {}, result, org="o"), timeout=2
        )
        assert ranked == units and ordered == frozenset()
        assert budget.cut == ["rerank cut at the deadline"]
        assert degradations.current() == [] and len(stub_model.calls) == 1
        assert local_rerank._turns().seat is None
    finally:
        stub_model.hold.set()
    await running


@pytest.mark.asyncio
async def test_a_memory_search_re_read_takes_no_seat_its_wall_budget_would_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh-hit re-read runs the whole memory search again within what is left of its
    wall budget, here 0.3 s, which cuts it there (`consistency._sequential_pass`). Its
    rerank, of org a, finds org b's inference running and another search of b waiting for
    the slot. Judged by its 5 s rerank timeout alone, it would take the seat from b's
    waiter and then be cut, and neither would rerank; with the pass's cut declared, it
    keeps its order as busy at once, and b's waiter keeps the seat and gets its turn."""
    import server.memory.app.search as search_package
    from server.core.datetimes import naive_utc_now
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import consistency
    from server.memory.app.search.budget import SearchBudget

    await _loaded()
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
    turns = local_rerank._turns()
    stub_model.hold = threading.Event()
    reread = _cands("r 1", "r 2")

    async def _search(input: MemorySearchInput) -> Any:
        ranked = await _local(reread, timeout_s=5, org=str(input.org))
        return SimpleNamespace(results=ranked, retrieval_work={})

    monkeypatch.setattr(search_package, "handle_memory_search", _search)
    monkeypatch.setattr("server.memory.store.read_your_writes_enabled", lambda: True)
    monkeypatch.setattr(consistency.pg, "enabled", lambda: False)
    fresh = SimpleNamespace(created_at=naive_utc_now().strftime("%Y-%m-%d %H:%M:%S"))
    try:
        held, waiting = await _held_with_seat(reranker, "b", "b")
        # The wall budget's clock starts here, after b's inference and waiter are set up.
        ctx = SimpleNamespace(
            input=MemorySearchInput(org="a", namespace="n", agent="x", query="q"),
            search_budget=SearchBudget(max_wall_ms=300),
            namespaces=["n"],
        )
        degradations.begin()
        out = await asyncio.wait_for(consistency._consistency_reread(ctx, [fresh]), 5)  # type: ignore[arg-type]
        assert out is not None and out.results is reread
        assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
        seat = turns.seat
        assert seat is not None and seat.org == "b" and not waiting.done()
    finally:
        stub_model.hold.set()
    assert await held == [1.0] and await waiting == [1.0]
    assert [docs for _, docs in stub_model.calls] == [["h 1"], ["s 1"]]


@pytest.mark.asyncio
async def test_a_memory_search_re_read_names_a_head_its_wall_budget_shortened(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh-hit re-read's wall budget is a deployment's cut, not the request's own
    deadline: at 0.9 s a pair, a re-read with 2 s of it left fits one of its three
    candidates in the cut less CUT_RESERVE_S, where two would end by the cut, and the
    request names the head `partly_reranked` in `degraded`, which keeps it out of caches."""
    import server.memory.app.search as search_package
    from server.core.datetimes import naive_utc_now
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import budget, consistency

    await _loaded()
    clock = _clock_held(monkeypatch)
    # the wall budget counts on that clock too, so the re-read starts with all 2 s of it
    monkeypatch.setattr(budget, "time", clock)
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate("r 1", 0.9)
    reread = _cands("r 1", "r 2", "r 3")

    async def _search(input: MemorySearchInput) -> Any:
        ranked = await _local(reread, timeout_s=8, org=str(input.org))
        return SimpleNamespace(results=ranked, retrieval_work={})

    monkeypatch.setattr(search_package, "handle_memory_search", _search)
    monkeypatch.setattr("server.memory.store.read_your_writes_enabled", lambda: True)
    monkeypatch.setattr(consistency.pg, "enabled", lambda: False)
    fresh = SimpleNamespace(created_at=naive_utc_now().strftime("%Y-%m-%d %H:%M:%S"))
    ctx = SimpleNamespace(
        input=MemorySearchInput(org="a", namespace="n", agent="x", query="q"),
        search_budget=budget.SearchBudget(max_wall_ms=2000, _started=clock.monotonic()),
        namespaces=["n"],
    )

    async def _pass() -> tuple[Any, list[str], bool]:
        # the pass binds the notes of the re-read it serves in its own context
        # (`_serve_notes_of`), so they are read there
        degradations.begin()
        out = await consistency._consistency_reread(ctx, [fresh])  # type: ignore[arg-type]
        return out, degradations.current(), degradations.keepable()

    out, degraded, keepable = await _answer(_pass())
    assert out is not None
    assert [c.content_excerpt for c in out.results] == ["r 1", "r 2", "r 3"]
    assert out.results[0].rank_score == 1.0 and out.results[1].rank_score is None
    assert degraded == ["rerank:local: partly_reranked (first 1 of 3 scored)"]
    assert not keepable


@pytest.mark.asyncio
async def test_a_context_pack_memory_section_names_a_head_its_sections_share_shortened(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A context.pack's sections stop at three quarters of its `deadline_ms`, a fixed cut
    (`context_pack._await_sections`), and its memories section runs memory search with the
    namespace's reranker. At 0.9 s a pair, a pack with 4 s of `deadline_ms` leaves its
    sections 3 s, so builtin:local fits the two of its candidates that end by that cut
    less CUT_RESERVE_S, where three would end by the cut. Memory search has no `partial`
    and the section finishes, so the request names the head `partly_reranked` in
    `degraded`, the one request deadline whose short head is named there, and the pack is
    not `partial` and is kept out of caches."""
    import server.memory.app.rerank as rerank_mod
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack
    from server.memory.domain.search_types import SearchHit
    from tests.unit.memory_search_fakes import install_search_fakes

    await _loaded()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 8.0)
    env = install_search_fakes(monkeypatch)
    texts = [f"memory {i}" for i in range(6)]
    env.hits_by_ns["ns"] = [
        SearchHit(
            memory_key=f"k{i}",
            memory_type="semantic",
            content_excerpt=text,
            distance=0.1 + i / 100,
            rank_score=0.9 - i / 100,
            version=1,
            identity=None,
        )
        for i, text in enumerate(texts)
    ]

    async def _local_config(org: str, ns: str) -> tuple[str, str]:
        return ("builtin:local", "")

    async def _no_writers(*a: Any, **k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(rerank_mod, "get_namespace_rerank_config", _local_config)
    monkeypatch.setattr("server.memory.store.actors_by_key", _no_writers)
    _clock_held(monkeypatch)
    handed = _handed(monkeypatch)
    query = "the serializer writes the wrong value"
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = 0.9 / (
        len(query) + len(texts[0]) + local_rerank.PAIR_CHARS
    )
    request = ContextPackInput(
        org="o",
        namespace="ns",
        agent="a",
        query=query,
        only_sections=["memories"],
        deadline_ms=4_000,
    )
    degradations.begin()
    out = await _answer(handle_context_pack(request), within_s=10)
    assert handed == [texts[:2]] and (out.partial, out.partial_reason) == (False, "")
    assert list(out.sections) == ["memories"]
    assert degradations.current() == ["rerank:local: partly_reranked (first 2 of 6 scored)"]
    assert not degradations.keepable()


@pytest.mark.asyncio
async def test_a_code_search_fan_out_member_takes_no_seat_its_fan_out_would_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A code.search over several namespaces cuts a member still running at its fan-out
    deadline, here 0.3 s (`search_fanout.run_all`). The member's rerank, of org a, finds
    org b's inference running and another search of b waiting for the slot. Judged by its
    5 s rerank timeout alone, it would take the seat from b's waiter and then be cut, and
    neither would rerank; with the fan-out's cut declared, it keeps its order as busy at
    once and answers, and b's waiter keeps the seat and gets its turn."""
    from server.code.app import search_fanout

    await _loaded()
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
    turns = local_rerank._turns()
    stub_model.hold = threading.Event()
    member = _cands("m 1", "m 2")

    async def _single(sub: CodeSearchInput) -> Any:
        return await _local(member, timeout_s=5, org="a")

    inp = CodeSearchInput(org="a", namespace="n1", namespaces=["n1"], query="q")
    try:
        held, waiting = await _held_with_seat(reranker, "b", "b")
        degradations.begin()
        answered, dropped = await asyncio.wait_for(
            search_fanout.run_all(inp, ["n1"], _single, timeout_ms=300), 5
        )
        assert list(answered) == ["n1"] and answered["n1"][0] is member and dropped == []
        assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
        seat = turns.seat
        assert seat is not None and seat.org == "b" and not waiting.done()
    finally:
        stub_model.hold.set()
    assert await held == [1.0] and await waiting == [1.0]
    assert [docs for _, docs in stub_model.calls] == [["h 1"], ["s 1"]]


@pytest.mark.asyncio
async def test_a_code_search_fan_out_member_takes_no_seat_for_an_inference_its_fan_out_would_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fan-out member with time to wait is judged by when its own inference would end,
    against the fan-out's deadline, which does not move: org b's inference should end in
    2 s and b's waiter is seated; org a's member, two pairs of 2 s each with 30 s to its
    rerank deadline, runs under a 2.8 s fan-out. Its wait would end 2.3 s away, after b's
    inference, but its first pair alone would end 4 s away. It keeps its order as busy at
    once and answers, and b's waiter keeps the seat. The loop's clock is held, so b's
    inference and the fan-out count from one time."""
    from server.code.app import search_fanout

    await _loaded()
    _clock_held(monkeypatch)
    reranker = local_rerank.reranker(catalog.DEFAULT_LOCAL_RERANK_MODEL)
    turns = local_rerank._turns()
    pair = len("q") + len("x 1") + local_rerank.PAIR_CHARS
    turns.rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = 2.0 / pair  # a pair takes 2 s
    stub_model.hold = threading.Event()
    member = _cands("m 1", "m 2")

    async def _single(sub: CodeSearchInput) -> Any:
        return await _local(member, timeout_s=30, org="a")

    inp = CodeSearchInput(org="a", namespace="n1", namespaces=["n1"], query="q")
    try:
        held, waiting = await _held_with_seat(reranker, "b", "b")
        degradations.begin()
        answered, dropped = await _answer(
            search_fanout.run_all(inp, ["n1"], _single, timeout_ms=2800)
        )
        assert list(answered) == ["n1"] and answered["n1"][0] is member and dropped == []
        assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
        seat = turns.seat
        assert seat is not None and seat.org == "b" and not waiting.done()
    finally:
        stub_model.hold.set()
    assert await held == [1.0]
    await _until(waiting.done)
    assert waiting.result() == [1.0]


@pytest.mark.asyncio
async def test_a_search_takes_no_seat_for_an_inference_its_fixed_cut_would_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fixed cut (`cut_deadline.cut_at`) bounds the inference a search would run after its
    wait, not only the wait: org a's inference should end in 2 s and a's waiter is seated; org b's
    search, a pair that takes 2 s with 30 s to its deadline, runs under a cut 2.8 s away.
    Its wait would end 2.3 s away, after a's inference, but its own inference would end
    4 s away, past the cut less CUT_RESERVE_S. It keeps its order as busy at once, and a's
    waiter keeps the seat and runs. The loop's clock is held, so a's inference and the cut
    count from one time."""
    await _loaded()
    _clock_held(monkeypatch)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    pair = len("q") + len("x 1") + local_rerank.PAIR_CHARS
    turns.rate[alias] = 2.0 / pair  # a pair takes 2 s
    stub_model.hold = threading.Event()
    try:
        held, waiting = await _held_with_seat(reranker, "a", "a")
        seat = turns.seat
        with cut_deadline.cut_at(asyncio.get_running_loop().time() + 2.8):
            with pytest.raises(local_rerank.Busy):
                await _answer(reranker.scores("q", ["o 1"], org="b", **_within(30)))
        assert turns.seat is seat and seat is not None and not seat.displaced
    finally:
        stub_model.hold.set()
    assert await held == [1.0]
    await _until(waiting.done)
    assert waiting.result() == [1.0]


@pytest.mark.asyncio
async def test_a_search_of_the_holders_org_takes_no_seat_for_an_inference_its_fixed_cut_would_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder's org is judged by its fixed cut too, not by its deadline alone. On a
    manual loop clock, org a's inference should end at 2 s, and a's next search, a pair
    that takes 2 s with 30 s to its deadline, runs under a cut at 2.8 s, which a's
    inference does not move. It keeps its order as busy at once and takes no seat. So does
    a's search of another alias, with no rate to judge its own inference by, under a cut at
    2.3 s, whose 500 ms reserve falls before a's inference should end."""
    await _loaded()
    other = next(
        a for a in sorted(catalog.LOCAL_RERANK_MODELS) if a != catalog.DEFAULT_LOCAL_RERANK_MODEL
    )
    await _loaded(other)
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    pair = len("q") + len("x 1") + local_rerank.PAIR_CHARS
    turns.rate[alias] = 2.0 / pair  # a pair takes 2 s
    stub_model.hold = threading.Event()

    async def _refused(model: local_rerank.LocalReranker, cut: float) -> None:
        with cut_deadline.cut_at(cut):
            search = asyncio.create_task(model.scores("q", ["s 1"], org="a", **_within(30)))
        await _until(lambda: search.done() or turns.seat is not None)
        assert turns.seat is None
        with pytest.raises(local_rerank.Busy):
            await search

    try:
        held = asyncio.create_task(reranker.scores("q", ["h 1"], org="a", **_within(30)))
        await _until(lambda: len(stub_model.calls) == 1)
        assert turns.running_ends == pytest.approx(2.0)
        await _refused(reranker, 2.8)
        assert other not in turns.rate
        await _refused(local_rerank.reranker(other), 2.3)
    finally:
        stub_model.hold.set()
    assert await held == [1.0]


@pytest.mark.asyncio
async def test_a_seated_search_starts_no_inference_its_fixed_cut_leaves_no_time_for(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search that waited is judged by its fixed cut again once it holds the slot, since
    the inference it waited for can run past when it should end. On a manual loop clock, at
    1 s a pair, org a's inference should end at 1 s, and org b's one-pair search, with 30 s
    to its deadline under a fixed cut at 4 s, takes the seat: its pair would end at 2 s.
    a's inference ends at 3.2 s and writes 3.2 s a pair, so b's would end at 6.4 s, past
    the cut less CUT_RESERVE_S, though 0.3 s of its wait is left: b keeps its order as
    busy, starts nothing and frees the slot."""
    await _loaded()
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 30.0)
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    alias = catalog.DEFAULT_LOCAL_RERANK_MODEL
    reranker = local_rerank.reranker(alias)
    turns = local_rerank._turns()
    pair = len("q") + len("x 1") + local_rerank.PAIR_CHARS
    turns.rate[alias] = 1.0 / pair  # a pair takes 1 s
    stub_model.hold = threading.Event()
    try:
        held = asyncio.create_task(reranker.scores("q", ["h 1"], org="a", **_within(30)))
        await _until(lambda: len(stub_model.calls) == 1)
        assert turns.running_ends == pytest.approx(1.0)
        with cut_deadline.cut_at(4.0):
            seated = asyncio.create_task(reranker.scores("q", ["s 1"], org="b", **_within(30)))
        await _until(lambda: turns.seat is not None)
        seat = turns.seat
        assert seat is not None and seat.org == "b"
        clock.advance(3.2)  # a's inference runs on past when it should end
    finally:
        stub_model.hold.set()
    assert await held == [1.0]
    with pytest.raises(local_rerank.Busy):
        await seated
    assert clock.t == pytest.approx(3.2) and len(stub_model.calls) == 1
    assert not turns.slot.locked() and turns.seat is None


@pytest.mark.parametrize("loop_kind", _LOOP_KINDS)
def test_code_search_s_stage_cuts_a_running_inference_with_no_provider_failure(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, loop_kind: str
) -> None:
    """A code.search whose `deadline_ms` leaves the rerank stage 0.6 s, less than
    LOOM_MEMORY_SEARCH_RERANK_TIMEOUT_S, starts its inference on a free slot with no rate
    yet, and the stage cuts it as it runs: the inference's own deadline, counted from the
    later call, has not passed, so the cut is the request's, named in `partial_reason`,
    with no provider failure and no timed-out rerank in `degraded`. The inference keeps
    the slot until it ends, and writes its rate."""

    async def _case() -> None:
        from server.code.app.search import rerank as code_rerank
        from server.code.domain.deadline import Budget
        from server.code.domain.units import CodeUnit

        await _loaded()
        monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 30.0)
        failures: list[str] = []
        monkeypatch.setattr(
            R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
        )
        turns = local_rerank._turns()
        stub_model.hold = threading.Event()
        units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(3)]
        budget = Budget(ms=code_rerank._PAGE_RESERVE_MS + 600)
        result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
        plan = ("builtin:local", 50, 300, None)
        degradations.begin()
        try:
            ranked, ordered = await asyncio.wait_for(
                code_rerank._rerank_stage(plan, "q", units, {}, result, org="o"), timeout=5
            )
            assert ranked == units and ordered == frozenset()
            assert budget.cut == ["rerank cut at the deadline"]
            assert len(stub_model.calls) == 1 and turns.slot.locked()
            assert failures == [] and degradations.current() == []
        finally:
            stub_model.hold.set()
        await _until(lambda: not turns.slot.locked())
        assert catalog.DEFAULT_LOCAL_RERANK_MODEL in turns.rate and failures == []

    _on_loop(loop_kind, _case)


def _priced(units: list[Any], seconds: float) -> int:
    """The default alias's rate, set so that code.search's query "q" over `units` takes
    `seconds`; returns the characters the rate counts for them."""
    chars = sum(
        len("q") + len(f"{u.path} {u.symbol}{u.signature}\n{u.body}") + local_rerank.PAIR_CHARS
        for u in units
    )
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = seconds / chars
    return chars


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("left_ms", "cut", "degraded"),
    [
        (30_000, [], ["rerank:local: input_order_kept (timeout spent before inference)"]),
        (7_500, ["rerank scored no candidate in the time left"], []),
    ],
    ids=["timeout", "deadline"],
)
async def test_code_search_starts_no_inference_its_checks_leave_too_little(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    left_ms: int,
    cut: list[str],
    degraded: list[str],
) -> None:
    """A code.search whose checks take 7 s, with each unit priced at 2 s, starts no
    inference, keeps its fused order and is not counted as reranked. With 30 s left in its
    stage it reranks with LOOM_MEMORY_SEARCH_RERANK_TIMEOUT_S, 8 s from the call, and names
    the timeout as what the checks spent in `degraded`. With 7.5 s left its request's own
    deadline set the end, so the refusal is that budget's cut, named in `partial_reason`
    as a short head is, and in no `degraded` entry."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    await _loaded()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 8.0)
    _spending_checks(monkeypatch, 7.0)
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(2)]
    _priced(units[:1], 2.0)
    dropped: list[str] = []
    budget = SimpleNamespace(
        left_ms=lambda: left_ms + code_rerank._PAGE_RESERVE_MS, drop=dropped.append
    )
    result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
    work: dict[str, Any] = {}
    degradations.begin()
    plan = ("builtin:local", 50, 300, None)
    assert await code_rerank._rerank_stage(plan, "q", units, work, result, org="o") == (
        units,
        frozenset(),
    )
    assert stub_model.calls == [] and dropped == cut and "inline_rerank_used" not in work
    assert degradations.current() == degraded and not degradations.keepable()
    assert not local_rerank._turns().slot.locked()


@pytest.mark.asyncio
async def test_code_search_names_its_rerank_cut_once_when_its_checks_outlast_its_deadline(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A code.search whose checks before the inference take 8 s of the 7.5 s its deadline
    leaves the rerank, as a stalled loop can, finds its end passed before it reaches the
    slot and names that as its budget's cut, `rerank scored no candidate in the time
    left`. The stage, which then sees a kept order past its cut, names nothing more, so
    `partial_reason` holds one reason for the stage."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain import deadline as code_deadline
    from server.code.domain.units import CodeUnit

    await _loaded()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 8.0)
    _spending_checks(monkeypatch, 8.0)
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(2)]
    _priced(units[:1], 2.0)
    budget = code_deadline.start(7_500 + code_rerank._PAGE_RESERVE_MS)
    assert budget is not None
    result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
    degradations.begin()
    plan = ("builtin:local", 50, 300, None)
    assert await code_rerank._rerank_stage(plan, "q", units, {}, result, org="o") == (
        units,
        frozenset(),
    )
    assert stub_model.calls == [] and budget.cut == ["rerank scored no candidate in the time left"]
    assert degradations.current() == [] and not degradations.keepable()


@pytest.mark.asyncio
async def test_code_search_starts_an_inference_its_stage_leaves_too_little_and_writes_its_rate(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a free slot, a code.search whose earlier stages leave the rerank stage less time
    than the rate prices its first unit at starts its inference all the same, as the
    checks took none of that time: the rate here says 2 s a unit for a stage of 1 s, and
    the inference takes 0.4 s. The first unit is scored, the short head named as the
    budget's cut, and the finished inference writes the new rate, which a search refused
    for the old one would never have replaced."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    await _loaded()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 8.0)
    clock = _spending_checks(monkeypatch, 0.0)
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(2)]
    chars = _priced(units[:1], 2.0)
    score = local_rerank.score

    def _taking(*args: Any) -> list[float]:
        clock.advance(0.4)
        return score(*args)

    monkeypatch.setattr(local_rerank, "score", _taking)
    cut: list[str] = []
    budget = SimpleNamespace(left_ms=lambda: 1000 + code_rerank._PAGE_RESERVE_MS, drop=cut.append)
    result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
    work: dict[str, Any] = {}
    degradations.begin()
    plan = ("builtin:local", 50, 300, None)
    _, ordered = await code_rerank._rerank_stage(plan, "q", units, work, result, org="o")
    assert ordered == frozenset({"u0"}) and work["inline_rerank_used"] == 1
    assert len(stub_model.calls) == 1 and degradations.current() == []
    assert cut == ["rerank first 1 of 2 scored"]
    await _until(lambda: not local_rerank._turns().slot.locked())
    rate = local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL]
    assert rate * chars == pytest.approx(0.4)


@pytest.mark.asyncio
async def test_code_search_names_its_cut_when_a_stalled_slot_wait_answers_busy_first(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A code.search's slot deadline falls with the stage's cut, here at 0.5 s, so its wait
    runs two 0.25 s slices. When the loop stalls past the cut after the first slice ends,
    the waiter resumes before the cut's timer runs, finds no time left and keeps its order
    as busy, and the timer is cancelled unfired: the stage names its cut all the same."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    await _loaded()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 30.0)
    monkeypatch.setattr(local_rerank, "_RECHECK_S", 0.25)
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    turns = local_rerank._turns()
    await turns.slot.acquire()  # the running inference, of org a
    turns.holder = "a"
    cut: list[str] = []
    budget = SimpleNamespace(
        left_ms=lambda: code_rerank._PAGE_RESERVE_MS + 500.0 - 1000 * clock.monotonic(),
        drop=cut.append,
    )
    result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(2)]
    plan = ("builtin:local", 50, 300, None)
    degradations.begin()
    searching = asyncio.create_task(
        code_rerank._rerank_stage(plan, "q", units, {}, result, org="b")
    )
    await _until(lambda: turns.seat is not None)
    clock.advance(0.25)  # the first slice is due
    # This step runs before the slice's end in the next loop turn; the stall it adds
    # puts the waiter's resumption, which that end queues, ahead of the cut's timer.
    await asyncio.sleep(0)
    clock.advance(0.3)
    await _until(searching.done)
    assert searching.result() == (units, frozenset())
    assert cut == ["rerank cut at the deadline"]
    assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
    assert turns.seat is None and stub_model.calls == []
    turns.release()


@pytest.mark.asyncio
@pytest.mark.parametrize("reranker", ["pick", "endpoint"])
@pytest.mark.parametrize(
    ("returns_s", "named"), [(3.5, True), (1.0, False)], ids=["past the cut", "before the cut"]
)
async def test_code_search_names_its_cut_for_any_kept_order_returned_past_it(
    monkeypatch: pytest.MonkeyPatch, reranker: str, returns_s: float, named: bool
) -> None:
    """The stage's check is not builtin:local's: a failed pick, or an endpoint that hands
    back its input, returning its kept order at or past the stage's 3 s cut before the
    cut's timer runs (as when the loop stalled) names the cut in `partial_reason`; one
    returning before the cut does not."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit
    from server.memory.app import rerank as memory_rerank

    clock = ManualClock(t=0.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(3)]

    # Each returns without yielding to the loop, so the cut's timer has not run.
    async def _failed_pick(client: Any, query: str, ranked: list[Any]) -> Any:
        clock.advance(returns_s)
        return ranked, 0, ""

    async def _handed_back(**kwargs: Any) -> Any:
        clock.advance(returns_s)
        return memory_rerank.RerankOutcome(kwargs["candidates"], "skipped", "error")

    if reranker == "pick":
        monkeypatch.setattr(code_rerank, "_pick_units", _failed_pick)
        plan: tuple[str, int, int, Any] = (BUILTIN_PICK, 50, 300, object())
    else:
        monkeypatch.setattr(memory_rerank, "rerank_outcome", _handed_back)
        plan = ("http://reranker.test/rerank", 50, 300, None)
    cut: list[str] = []
    budget = SimpleNamespace(
        left_ms=lambda: code_rerank._PAGE_RESERVE_MS + 3000.0 - 1000 * clock.monotonic(),
        drop=cut.append,
    )
    result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
    work: dict[str, Any] = {}
    out = await code_rerank._rerank_stage(plan, "q", units, work, result, org="o")
    assert out == (units, frozenset())
    assert cut == (["rerank cut at the deadline"] if named else [])
    assert work == ({"pick_failed": 1} if reranker == "pick" else {})


@pytest.mark.asyncio
@pytest.mark.parametrize("checks_s", [0.0, 1.0], ids=["no checks", "slow checks"])
async def test_code_search_takes_no_seat_its_deadline_would_cut(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch, checks_s: float
) -> None:
    """A code.search whose `deadline_ms` leaves the rerank stage less than the rerank
    timeout is judged at the slot by what it leaves, counted from the rerank's call: by
    the later timeout, a search of another org would take the seat from the holder's
    org's waiter and then be cut by the stage, and both keep their order. The running
    inference should end at 4 s and the stage has 3.5 s, its checks taking `checks_s` of
    them: the search keeps its order as busy at once, and the waiter keeps the seat."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    await _loaded()
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 8.0)
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    held = ["h 1"] * 20
    pair = len("q") + len("h 1") + local_rerank.PAIR_CHARS
    turns = local_rerank._turns()
    turns.rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = 4.0 / (len(held) * pair)
    stub_model.hold = threading.Event()
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(2)]
    cut: list[str] = []
    budget = SimpleNamespace(
        left_ms=lambda: 3_500.0 + code_rerank._PAGE_RESERVE_MS, drop=cut.append
    )
    result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
    plan = ("builtin:local", 50, 300, None)
    try:
        running = asyncio.create_task(_local(_cands(*held), timeout_s=30, org="a"))
        await _until(lambda: len(stub_model.calls) == 1)
        waiting = asyncio.create_task(_local(_cands("w 1", "w 2"), timeout_s=30, org="a"))
        await _until(lambda: turns.seat is not None)
        assert turns.running_ends == pytest.approx(4.0)

        async def _slow_checks() -> None:
            clock.advance(checks_s)

        monkeypatch.setattr(R.customer, "require", _slow_checks)
        degradations.begin()
        searching = asyncio.create_task(
            code_rerank._rerank_stage(plan, "q", units, {}, result, org="b")
        )
        await _until(lambda: searching.done() or waiting.done())
        assert not waiting.done() and turns.seat is not None and turns.seat.org == "a"
        assert await searching == (units, frozenset())
        assert cut == [] and degradations.current() == ["rerank:local: input_order_kept (busy)"]
    finally:
        stub_model.hold.set()
    await running
    out = await waiting
    assert [c.content_excerpt for c in out] == ["w 2", "w 1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("left_ms", "deadline"),
    [(None, 8.0), (2_600.0, 2.5), (20_000.0, 8.0)],
    ids=["no budget", "stage first", "setting first"],
)
async def test_code_search_bounds_builtin_local_by_its_stage_or_the_setting(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    left_ms: float | None,
    deadline: float,
) -> None:
    """builtin:local's slot deadline in code.search is what its `deadline_ms` leaves the
    rerank stage or LOOM_MEMORY_SEARCH_RERANK_TIMEOUT_S from the call, whichever comes
    first, and the slot counts the time the checks take from that call (`Spent`)."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 8.0)
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)
    seen: list[tuple[float, float]] = []

    async def _scores(
        self: Any, query: str, passages: list[str], *, deadline: float, since: float, org: str
    ) -> list[float]:
        seen.append((deadline, since))
        return [0.0] * len(passages)

    monkeypatch.setattr(local_rerank.LocalReranker, "scores", _scores)
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(3)]
    budget = None
    if left_ms is not None:
        budget = SimpleNamespace(left_ms=lambda: left_ms, drop=lambda reason: None)
    result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
    plan = ("builtin:local", 50, 300, None)
    await code_rerank._rerank_stage(plan, "q", units, {}, result, org="o")
    assert seen == [(deadline, 0.0)]


@pytest.mark.asyncio
async def test_code_search_leaves_another_reranker_to_its_stage_s_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only builtin:local reads what code.search's budget leaves the stage. Another reranker
    gets no timeout, so what its `deadline_ms` leaves the stage cuts it there, as the
    request's deadline, and not inside `rerank`, where a timeout counts a provider
    failure."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    seen: list[float | None] = []

    async def _rerank(*, candidates: list[Any], timeout_s: float | None = None, **_kw: Any) -> Any:
        seen.append(timeout_s)
        return R.RerankOutcome(candidates, "skipped", "error")

    monkeypatch.setattr(R, "rerank_outcome", _rerank)
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(3)]
    budget = SimpleNamespace(left_ms=lambda: 2_600.0, drop=lambda reason: None)
    result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
    plan = code_rerank._rerank_plan("acme", units, {}, prose=False)
    await code_rerank._rerank_stage(plan, "q", units, {}, result, org="o")
    assert seen == [None]


@pytest.mark.asyncio
async def test_knowledge_search_counts_a_deadline_passed_waiting_for_the_slot_as_busy(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """knowledge.search's rerank timeout reaches builtin:local, which bounds the wait for
    its slot itself: a search whose timeout ends there is busy, not a cut rerank."""
    from server.knowledge.app import knowledge_search as ks

    await _loaded()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    monkeypatch.setattr(settings, "knowledge_search_rerank_timeout_s", 0.05)
    stub_model.hold = threading.Event()
    hits = _doc_hits(3)
    try:
        running = asyncio.create_task(_local(_cands("a 1", "b 2"), timeout_s=5))
        await _until(lambda: len(stub_model.calls) == 1)
        degradations.begin()
        out, reranked, leg, _ = await asyncio.wait_for(
            ks._rerank("builtin:local", "q", hits, 3, org="o"), 2
        )
        # no inference ran: the reranker took no call
        assert (out, reranked, leg.state, leg.reason) == (hits, [], "skipped", "unavailable")
        assert degradations.current() == ["rerank:local: input_order_kept (busy)"]
        assert failures == [] and len(stub_model.calls) == 1
        assert local_rerank._turns().seat is None
    finally:
        stub_model.hold.set()
    await running


@pytest.mark.asyncio
async def test_knowledge_search_cutting_an_inference_at_its_own_deadline_is_no_failure(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    in_memory_spans: Any,
) -> None:
    """As knowledge.search's cut of any other reranker: the search's own deadline, a
    partial note, no provider failure, and a span that ends without an error;
    memory.search's timeout, the reranker's own, still counts one and fails its span."""
    from opentelemetry.trace import StatusCode

    from server.knowledge.app import knowledge_search as ks

    def span_errors() -> list[bool]:
        spans = in_memory_spans.get_finished_spans()
        return [s.status.status_code is StatusCode.ERROR for s in spans if s.name == "rerank.local"]

    await _loaded()
    failures: list[str] = []
    monkeypatch.setattr(
        R.provider_health, "record_failure", lambda provider, err: failures.append(provider)
    )
    monkeypatch.setattr(settings, "knowledge_search_rerank_timeout_s", 0.05)
    stub_model.delay_s = 0.3
    hits = _doc_hits(3)
    degradations.begin()
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        out, reranked, leg, _ = await asyncio.wait_for(
            ks._rerank("builtin:local", "q", hits, 3, org="o"), 2
        )
    assert (out, reranked, leg.state, leg.reason) == (hits, [], "skipped", "timeout")
    assert degradations.current() == ["rerank:local: input_order_kept (TimeoutError)"]
    assert failures == [] and _warned(caplog) == []
    assert span_errors() == [False]
    await _until(lambda: not local_rerank._turns().slot.locked())
    cands = _cands("a 1", "b 2")
    degradations.begin()
    assert await _local(cands, timeout_s=0.05) is cands  # memory.search's own timeout
    assert degradations.current() == ["rerank:local: input_order_kept (TimeoutError)"]
    assert failures == ["rerank:local"]
    assert span_errors() == [False, True]
    await _until(lambda: not local_rerank._turns().slot.locked())  # no thread outlives it


def test_code_search_default_rerank_reads_its_top_whichever_the_reranker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deployment's code.search default rerank hands `code_search_rerank_top` units to
    whichever reranker it names: builtin:local scores at most the first LOCAL_RERANK_TOP of
    them, and the stage counts only the units it scored as ordered, as for a request naming
    it (`test_code_search_names_only_the_units_builtin_local_scored`)."""
    from server.code.app.search import rerank as code_rerank

    monkeypatch.setattr(settings, "code_search_rerank_kinds", "responsibility")
    monkeypatch.setattr(settings, "code_search_rerank_top", 50)
    tops = {}
    for endpoint in ("builtin:local", "builtin:openai"):
        monkeypatch.setattr(settings, "code_search_rerank_default", endpoint)
        tops[endpoint] = code_rerank._default_rerank({"question_kind": "responsibility"})[1]
    assert tops == {"builtin:local": 50, "builtin:openai": 50}


@pytest.mark.asyncio
async def test_code_search_names_only_the_units_builtin_local_scored(
    stub_model: type[_StubCrossEncoder], in_memory_spans: Any
) -> None:
    """A request's reranker gets 50 units, builtin:local too; it scores the first 30, so the
    stage names those 30 as ordered (`ordered_count`) and leaves the rest in fused order.
    The stage's span counts the 50 it handed, builtin:local's the 30 it read and scored."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    await _loaded()
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(60)]
    plan = code_rerank._rerank_plan("builtin:local", units, {}, prose=False)
    assert plan[:3] == ("builtin:local", 50, 300)
    result = SimpleNamespace(budget=None, score_explanation_extra="", pick_confidence="")
    ranked, ordered = await code_rerank._rerank_stage(plan, "q", units, {}, result, org="o")
    assert len(stub_model.calls[0][1]) == LOCAL_RERANK_TOP
    assert ordered == {f"u{i}" for i in range(LOCAL_RERANK_TOP)}
    assert [u.unit_id for u in ranked] == [
        *(f"u{i}" for i in reversed(range(LOCAL_RERANK_TOP))),
        *(f"u{i}" for i in range(LOCAL_RERANK_TOP, 60)),
    ]
    spans = {s.name: s.attributes for s in in_memory_spans.get_finished_spans()}
    assert spans["code.search.rerank"]["loom.code.results"] == 50
    local = spans["rerank.local"]
    assert (local["candidates"], local["scored"]) == (LOCAL_RERANK_TOP, LOCAL_RERANK_TOP)


def _fit(monkeypatch: pytest.MonkeyPatch, n: int) -> None:
    """Every search scores its first `n` candidates (`_Turns.fits`)."""
    monkeypatch.setattr(
        local_rerank._Turns, "fits", lambda self, alias, deadline, heads, starts=None: n
    )


@pytest.mark.asyncio
async def test_code_search_names_only_the_head_builtin_local_scored_in_time(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """When builtin:local scores only the first 12 of its 30 units in time, the stage names
    those 12 as ordered: the other 18 stay in fused order after them, where a later stage
    may move them as it moves any unit the reranker did not order."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    await _loaded()
    _fit(monkeypatch, 12)
    handed = _handed(monkeypatch)
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(60)]
    plan = code_rerank._rerank_plan("builtin:local", units, {}, prose=False)
    result = SimpleNamespace(budget=None, score_explanation_extra="", pick_confidence="")
    ranked, ordered = await code_rerank._rerank_stage(plan, "q", units, {}, result, org="o")
    assert len(handed[0]) == 12
    assert ordered == {f"u{i}" for i in range(12)}
    assert [u.unit_id for u in ranked] == [
        *(f"u{i}" for i in reversed(range(12))),
        *(f"u{i}" for i in range(12, 60)),
    ]
    assert result.score_explanation_extra == "rerank=builtin"


_TIMEOUT_HEAD = ["rerank:local: partly_reranked (first 8 of 10 scored)"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("left_ms", "scored", "cut", "degraded"),
    [
        (None, 8, [], _TIMEOUT_HEAD),
        (2_600.0, 2, ["rerank first 2 of 10 scored"], []),
        (20_000.0, 8, [], _TIMEOUT_HEAD),
    ],
    ids=["none", "2.5s", "20s"],
)
async def test_code_search_fits_the_head_to_what_its_deadline_leaves_the_rerank(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    left_ms: float | None,
    scored: int,
    cut: list[str],
    degraded: list[str],
) -> None:
    """code.search's builtin:local head fits LOOM_MEMORY_SEARCH_RERANK_TIMEOUT_S, or what its
    `deadline_ms` leaves the stage when that comes first: at 0.9 s a pair, 8 of 10 units
    fit the 8 s timeout, and 2 fit the 2.5 s a request budget leaves it. The timeout's
    short head is a fallback, named `partly_reranked` in `degraded`; the budget's is the
    budget at work, named in its cut (`partial_reason`) and not in `degraded`."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    await _loaded()
    _clock_held(monkeypatch)
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 8.0)
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(10)]
    excerpt = "p0.py \nbody 0"  # what each unit sends, digits aside (`_rerank_units`)
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate(excerpt, 0.9)
    dropped: list[str] = []
    budget = None
    if left_ms is not None:
        budget = SimpleNamespace(left_ms=lambda: left_ms, drop=dropped.append)
    handed = _handed(monkeypatch)
    plan = code_rerank._rerank_plan("builtin:local", units, {}, prose=False)
    result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
    degradations.begin()
    _, ordered = await code_rerank._rerank_stage(plan, "q", units, {}, result, org="o")
    assert len(handed[0]) == scored
    assert ordered == {f"u{i}" for i in range(scored)}
    assert dropped == cut and degradations.current() == degraded
    assert not degradations.keepable()


@pytest.mark.asyncio
async def test_code_search_serves_a_head_fitted_to_its_deadline_however_long_the_checks_take(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """builtin:local counts its timeout from its call, before its checks, which can wait on
    a store read, so a code.search head fitted to what its deadline leaves the stage ends
    before the stage's cut. At 1 s a pair, with 3.5 s left and 1 s of checks, two units fit
    and are served, named in the budget's cut; counted from after the checks, three would,
    and the third would end past the stage's cut, which throws every score away."""
    from server.code.app.search import rerank as code_rerank
    from server.code.domain.units import CodeUnit

    await _loaded()
    clock = ManualClock(t=0.0)
    monkeypatch.setattr(local_rerank, "_clock", clock.monotonic)
    monkeypatch.setattr(asyncio.get_running_loop(), "time", clock.monotonic)

    async def _slow_checks() -> None:
        clock.advance(1.0)

    monkeypatch.setattr(R.customer, "require", _slow_checks)
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 8.0)
    stub_model.clock, stub_model.pair_s = clock, 1.0
    units = [CodeUnit(unit_id=f"u{i}", path=f"p{i}.py", body=f"body {i}") for i in range(5)]
    excerpt = "p0.py \nbody 0"  # what each unit sends, digits aside (`_rerank_units`)
    local_rerank._turns().rate[catalog.DEFAULT_LOCAL_RERANK_MODEL] = _pair_rate(excerpt, 1.0)
    cut: list[str] = []
    budget = SimpleNamespace(
        left_ms=lambda: 3_500.0 + code_rerank._PAGE_RESERVE_MS, drop=cut.append
    )
    handed = _handed(monkeypatch)
    plan = code_rerank._rerank_plan("builtin:local", units, {}, prose=False)
    result = SimpleNamespace(budget=budget, score_explanation_extra="", pick_confidence="")
    _, ordered = await code_rerank._rerank_stage(plan, "q", units, {}, result, org="o")
    assert len(handed[0]) == 2
    assert ordered == {"u0", "u1"} and cut == ["rerank first 2 of 5 scored"]


class _LocalHead:
    """builtin:local's reranker scoring the first `scored` passages it is handed."""

    def __init__(self, scored: int) -> None:
        self.scored = scored

    async def scores(self, query: str, passages: list[str], **kw: Any) -> list[float]:
        return [1.0] * min(self.scored, len(passages))


def _code_search_local_head(
    monkeypatch: pytest.MonkeyPatch, scored: int, **kw: Any
) -> tuple[dict[str, Any], list[Any]]:
    """The registered code.search's reply naming builtin:local, which scores the first
    `scored` of the four units its legs rank, and what it wrote to the memo."""
    from tests.unit.code_search_world import PickModel
    from tests.unit.test_code_search_pick import _handle

    async def _checks() -> None:
        return None

    monkeypatch.setattr(R, "local_rerank_unserved", lambda alias, served: "")
    monkeypatch.setattr(R.customer, "require", _checks)
    monkeypatch.setattr(local_rerank, "reranker", lambda alias: _LocalHead(scored))
    return _handle(monkeypatch, PickModel(""), rerank="builtin:local", **kw)


@pytest.mark.parametrize(
    ("deadline_ms", "partial_reason", "degraded"),
    [
        (None, None, ["rerank:local: partly_reranked (first 1 of 4 scored)"]),
        (5_000, "deadline 5000 ms: rerank first 1 of 4 scored", []),
    ],
    ids=["timeout", "deadline"],
)
def test_a_code_search_head_its_deadline_shortened_is_a_budget_cut_and_neither_is_memoized(
    installed: None,
    monkeypatch: pytest.MonkeyPatch,
    deadline_ms: int | None,
    partial_reason: str | None,
    degraded: list[str],
) -> None:
    """A code.search builtin:local head shortened by the rerank timeout is a fallback, named
    `partly_reranked` in `degraded`. One shortened by the request's `deadline_ms`, which
    sets the rerank's end when it leaves less than the timeout, is the budget at work:
    named in `partial_reason` and not in `degraded`. Neither answer is memoized, since a
    later search may score the whole head; one that scored it is."""
    whole, puts = _code_search_local_head(monkeypatch, 4)
    assert "partial" not in whole and len(puts) == 1
    degradations.begin()
    short, puts = _code_search_local_head(monkeypatch, 1, deadline_ms=deadline_ms)
    assert short.get("partial", False) is (partial_reason is not None)
    assert short.get("partial_reason") == partial_reason
    assert degradations.current() == degraded and puts == []


@pytest.mark.parametrize(
    ("deadline_ms", "degraded"),
    [(None, ["rerank:local: partly_reranked (first 1 of 4 scored)"]), (2_000, [])],
    ids=["no deadline", "deadline before the fan-out timeout"],
)
def test_a_code_search_fan_out_names_a_member_s_short_head_by_what_set_its_end(
    installed: None, monkeypatch: pytest.MonkeyPatch, deadline_ms: int | None, degraded: list[str]
) -> None:
    """A code.search over two namespaces whose members' builtin:local heads are shorter
    than the units they read. With no `deadline_ms`, nothing but the rerank timeout and the
    fan-out's own timeout ends a member, so the request names the head `partly_reranked`
    in `degraded` and the answer is not `partial`. With 2 s of `deadline_ms`, before the
    3 s fan-out timeout, each member's budget set its rerank's end, so each member's
    `partial_reason` names the head and `degraded` does not. Neither answer writes a member
    to the memo; members that score their whole head do."""
    from server.code.app import search_fanout

    async def _authorized(org: str, namespaces: list[str], **_kw: Any) -> None:
        return None

    monkeypatch.setattr(search_fanout, "authorize", _authorized)
    monkeypatch.setattr(settings, "code_search_fanout_timeout_ms", 3_000)
    degradations.begin()
    whole, puts = _code_search_local_head(monkeypatch, 4, namespaces=["n", "m"])
    assert "partial" not in whole and degradations.current() == [] and len(puts) == 2
    degradations.begin()
    short, puts = _code_search_local_head(
        monkeypatch, 1, namespaces=["n", "m"], deadline_ms=deadline_ms
    )
    assert degradations.current() == degraded and puts == []
    if deadline_ms is None:
        assert "partial" not in short
    else:
        reasons = short["partial_reason"].split("; ")
        assert short["partial"] is True and sorted(r.split(":")[0] for r in reasons) == ["m", "n"]
        assert all(r.endswith(" ms: rerank first 1 of 4 scored") for r in reasons)


@pytest.mark.asyncio
async def test_knowledge_search_serves_a_head_scored_in_time_before_the_rest(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """knowledge.search serves the head builtin:local scored in its order, each hit with its
    score, then the rest of its pool and the hits past it in fused order, and counts only
    that head as the reranker's order."""
    from server.knowledge.app import knowledge_search as ks

    await _loaded()
    _fit(monkeypatch, 2)
    hits = _doc_hits(5)
    degradations.begin()
    out, reranked, leg, _ = await ks._rerank("builtin:local", "q", hits, 3, org="o")
    assert reranked == out[:2] and leg.state == "applied"
    assert [h.content for h in out] == ["text 1", "text 0", "text 2", "text 3", "text 4"]
    assert [h.rerank_score for h in out] == [1.0, 0.0, None, None, None]
    assert degradations.current() == ["rerank:local: partly_reranked (first 2 of 3 scored)"]


@pytest.mark.asyncio
@pytest.mark.parametrize("slow", ["load", "inference"])
async def test_knowledge_search_keeps_its_fused_order_within_the_bound(
    stub_model: type[_StubCrossEncoder],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    slow: str,
) -> None:
    from server.knowledge.app import knowledge_search as ks

    gate = threading.Event()
    # knowledge.search's own rerank timeout bounds it, not memory.search's
    monkeypatch.setattr(settings, "knowledge_search_rerank_timeout_s", 0.1)
    monkeypatch.setattr(settings, "memory_search_rerank_timeout_s", 30.0)
    if slow == "load":
        monkeypatch.setattr(
            local_models, "model_dir", lambda alias, family=None: gate.wait(5) and tmp_path
        )
    else:
        await _loaded()
        stub_model.hold = gate
    hits = _doc_hits(3)
    try:
        out, reranked, leg, _ = await asyncio.wait_for(
            ks._rerank("builtin:local", "q", hits, 3, org="o"), 2
        )
    finally:
        gate.set()
        await _loaded()  # the loader's write to `made` lands in this test, not a later one
    # A model still loading took no call; an inference past the bound timed out.
    reason = "unavailable" if slow == "load" else "timeout"
    assert (out, reranked, leg.state, leg.reason) == (hits, [], "skipped", reason)
    assert len(stub_model.made) == 1


def _hit(key: str, score: float, text: str) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=text,
        distance=1.0 - score,
        similarity=score,
        rank_score=score,
        source="fact",
        session_id="s1",
        namespace="n",
    )


@pytest.mark.asyncio
async def test_an_identifier_pin_keeps_its_slot_and_is_not_scored(
    stub_model: type[_StubCrossEncoder],
) -> None:
    """memory.search sends the local reranker only the rows no identifier pin holds."""
    from server.memory.app.search import ranking

    await _loaded()
    pinned = _hit("ERR_4012", 0.9, "pinned 0.0")
    pinned.score_components["identifier_match"] = 1.0
    hits = [_hit("a", 0.8, "a 0.1"), pinned, _hit("b", 0.6, "b 0.9"), _hit("c", 0.5, "c 0.5")]
    ctx = SimpleNamespace(
        input=SimpleNamespace(org="o", query="q", namespace="n", search_mode="semantic"),
        endpoint="builtin:local",
        prompt_template="",
        all_hits=hits,
        chronological_intent=None,
        actual_work={},
    )
    await ranking._run_external_rerank(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["b", "ERR_4012", "c", "a"]
    assert stub_model.calls == [("q", ["a 0.1", "b 0.9", "c 0.5"])]


@pytest.mark.asyncio
async def test_memory_search_serves_a_partial_head_with_its_note_and_the_rest_unmoved(
    stub_model: type[_StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    """memory.search with a head of two of five that fits: the two are ordered by score,
    the three after them keep their places and their own scores, and the note reaches the
    list memory.search answers as `degraded`."""
    from server.memory.app.search import ranking

    await _loaded()
    _fit(monkeypatch, 2)
    hits = [
        _hit("a", 0.9, "a 0.1"),
        _hit("b", 0.8, "b 0.9"),
        _hit("c", 0.7, "c 0.5"),
        _hit("d", 0.6, "d 0.7"),
        _hit("e", 0.5, "e 0.3"),
    ]
    ctx = SimpleNamespace(
        input=SimpleNamespace(org="o", query="q", namespace="n", search_mode="semantic"),
        endpoint="builtin:local",
        prompt_template="",
        all_hits=hits,
        chronological_intent=None,
        actual_work={},
    )
    degradations.begin()
    await ranking._run_external_rerank(ctx)
    assert stub_model.calls == [("q", ["a 0.1", "b 0.9"])]
    assert [h.memory_key for h in ctx.all_hits] == ["b", "a", "c", "d", "e"]
    assert [h.rank_score for h in ctx.all_hits] == [0.9, 0.8, 0.7, 0.6, 0.5]
    assert [h.score_components[RANK_SCORE_PRE_RERANK] for h in ctx.all_hits] == [
        0.8,
        0.9,
        0.7,
        0.6,
        0.5,
    ]
    assert degradations.current() == ["rerank:local: partly_reranked (first 2 of 5 scored)"]


@pytest.mark.parametrize(
    ("endpoint", "why"),
    [
        (
            "builtin:local:jina-v1-turbo",
            "builtin:local:jina-v1-turbo is not served here: LOOM_LOCAL_RERANKERS lists jina-v1-tiny",
        ),
        (
            "builtin:local",
            "builtin:local needs the fastembed package, which this install lacks: install the"
            " server with the local-embedder extra",
        ),
    ],
    ids=["unlisted", "no-fastembed"],
)
@pytest.mark.asyncio
async def test_a_stored_alias_this_install_cannot_serve_plans_as_no_reranker(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, why: str
) -> None:
    """A namespace row naming an alias this install does not serve: the search plans as
    with no reranker, its unmatched rows pruned and no reranker's pool taken, and says why
    in `degraded`."""
    from server.core import ch
    from server.memory.app.search import plan
    from server.memory.app.search.scope import _SearchRun
    from server.memory.domain.query_planner import MemorySearchPlan

    class _CH:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, str]:
            return {"rerank_endpoint": endpoint, "rerank_prompt_template": ""}

    monkeypatch.setattr(ch, "get_client", lambda: _CH())
    monkeypatch.setattr(settings, "local_rerankers", "jina-v1-tiny")
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: endpoint != "builtin:local")
    monkeypatch.setattr(R, "_LOCAL_UNSERVED_ROW_LOGGED", R.LogOnce())
    degradations.begin()
    planned = MemorySearchPlan(
        search_mode="bm25_hybrid",
        hyde=False,
        include_top_n_unmatched=100,
        rerank="",
        planes=["fact", "lexical", "unmatched"],
        reason="aggregational",
    )
    run = _SearchRun(
        rerank_override="",
        rerank_cfg_task=asyncio.ensure_future(R.get_namespace_rerank_config("o", "n")),
        calibration_task=cast(Any, None),  # not read here
        fanout_task=None,
    )
    asked = MemorySearchInput(**_MEMORY_IDENT)
    sent, replanned, used, _ = await plan._resolve_rerank_endpoint(asked, planned, run, {})
    assert used == ""
    assert replanned.include_top_n_unmatched == sent.include_top_n_unmatched == 0
    assert "unmatched" not in replanned.planes
    assert degradations.current() == [f"rerank:local: input_order_kept ({why})"]


@pytest.mark.asyncio
async def test_each_search_on_a_stored_unserved_alias_notes_it_and_its_row_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, installed: None
) -> None:
    """Each search's config read names the alias in `degraded`; the warning, which names
    the org and namespace that store it, is logged once per row."""
    from server.core import ch

    class _CH:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, str]:
            return {"rerank_endpoint": "builtin:local:jina-v1-turbo", "rerank_prompt_template": ""}

    monkeypatch.setattr(ch, "get_client", lambda: _CH())
    monkeypatch.setattr(settings, "local_rerankers", "jina-v1-tiny")
    monkeypatch.setattr(R, "_LOCAL_UNSERVED_ROW_LOGGED", R.LogOnce())
    notes = []
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        for _ in range(2):
            degradations.begin()
            assert await R.get_namespace_rerank_config("acme", "ns") == ("", "")
            notes.append(degradations.current())
    assert (
        notes
        == [
            [
                "rerank:local: input_order_kept (builtin:local:jina-v1-turbo is not served here:"
                " LOOM_LOCAL_RERANKERS lists jina-v1-tiny)"
            ]
        ]
        * 2
    )
    warned = [m for m in _warned(caplog) if "cannot run" in m]
    assert warned == [
        "acme/ns stores a reranker this install cannot run (builtin:local:jina-v1-turbo is not"
        " served here: LOOM_LOCAL_RERANKERS lists jina-v1-tiny): not reranked"
    ]
