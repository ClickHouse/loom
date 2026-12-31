"""The key axis is on, off, or decided per
namespace from key reuse; the request still wins; the probe is cached."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.app.retrieval import SearchQuery
from server.memory.app.retrieval import key_axis as ms
from server.memory.app.retrieval.key_axis import (
    key_axis_auto,
    key_axis_from_reuse,
    resolve_key_axis,
)
from server.settings import Settings


class _CH:
    def __init__(self, share: float | None, fail: bool = False) -> None:
        self.share, self.fail, self.calls = share, fail, 0

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("boom")
        return [{"reused_share": self.share}] if self.share is not None else []


def _q(ns: str = "ns", **kw: Any) -> SearchQuery:
    return SearchQuery(
        org="clickhouse",
        namespace=ns,
        scope="private",
        agent="bot",
        embedding_model="m",
        query_vec=[0.1] * 8,
        top_k=10,
        **kw,
    )


@pytest.fixture(autouse=True)
def _clear_cache():
    ms._KEY_AXIS_AUTO.clear()
    yield
    for probe in ms._PROBES._running.values():  # a probe a failed test left waiting
        probe.cancel()
    ms._PROBES._running.clear()


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        memory_search_key_axis="auto",
        memory_search_key_axis_auto_reuse_share=0.08,
        memory_search_key_axis_auto_ttl_seconds=600,
    )


def test_mode_default_and_reuse_threshold() -> None:
    assert Settings.model_fields["memory_search_key_axis"].default == "auto"
    assert key_axis_from_reuse(0.136, 0.08) and not key_axis_from_reuse(0.03, 0.08)
    # measured corpora sit at 0.064-0.075 (attribute keys, fresh writes) and
    # 0.027-0.037 (chat); the default splits them.
    thr = Settings.model_fields["memory_search_key_axis_auto_reuse_share"].default
    assert thr == 0.05
    assert key_axis_from_reuse(0.064, thr) and key_axis_from_reuse(0.069, thr)
    assert not key_axis_from_reuse(0.037, thr) and not key_axis_from_reuse(0.027, thr)


@pytest.mark.asyncio
async def test_auto_decides_per_namespace_and_caches() -> None:
    s = _settings()
    ch = _CH(0.136)  # support-bot-shaped keys
    assert await resolve_key_axis(_q("supportbot"), ch=ch, settings_obj=s) is True
    assert await resolve_key_axis(_q("supportbot"), ch=ch, settings_obj=s) is True
    assert ch.calls == 1  # cached
    ch2 = _CH(0.03)  # extractor keys
    assert await resolve_key_axis(_q("kcurve"), ch=ch2, settings_obj=s) is False
    assert ms._KEY_AXIS_AUTO.get(("clickhouse", "kcurve"))[1] == 0.03
    # the request wins over auto both ways
    assert await resolve_key_axis(_q("kcurve", key_axis=True), ch=ch2, settings_obj=s) is True
    assert await resolve_key_axis(_q("supportbot", key_axis=False), ch=ch, settings_obj=s) is False
    # on / off settings never probe
    s.memory_search_key_axis = "off"
    ch3 = _CH(0.9)
    assert await resolve_key_axis(_q("x"), ch=ch3, settings_obj=s) is False and ch3.calls == 0
    s.memory_search_key_axis = "on"
    assert await resolve_key_axis(_q("x"), ch=ch3, settings_obj=s) is True and ch3.calls == 0


@pytest.mark.asyncio
async def test_failed_probe_reads_off_and_is_cached() -> None:
    s = _settings()
    ch = _CH(None, fail=True)
    assert await key_axis_auto("clickhouse", "bad", ch=ch, settings_obj=s) is False
    assert await key_axis_auto("clickhouse", "bad", ch=ch, settings_obj=s) is False
    assert ch.calls == 1
    # A threshold every share meets still leaves a failed probe off.
    s.memory_search_key_axis_auto_reuse_share = 0.0
    assert await key_axis_auto("clickhouse", "bad", ch=ch, settings_obj=s) is False
    assert ms._KEY_AXIS_AUTO.get(("clickhouse", "bad"))[1] is None


@pytest.mark.asyncio
async def test_a_changed_threshold_applies_to_the_cached_share() -> None:
    """The probe's share is cached, not its decision: a live threshold change
    moves the key axis without waiting out the TTL or probing again."""
    s = _settings()
    ch = _CH(0.06)
    assert await key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=s) is False
    s.memory_search_key_axis_auto_reuse_share = 0.05
    assert await key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=s) is True
    assert ms._KEY_AXIS_AUTO.get(("clickhouse", "ns"))[1] == 0.06
    assert ch.calls == 1


@pytest.mark.parametrize(
    "values",
    [
        {"memory_search_key_axis_auto_reuse_share": 1.5},
        {"memory_search_key_axis_auto_reuse_share": -0.1},
        {"memory_search_key_axis_auto_ttl_seconds": 0},
    ],
)
def test_a_share_outside_zero_to_one_or_a_ttl_under_a_second_is_refused(
    values: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **values)  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_the_reuse_probe_leaves_import_keys_out() -> None:
    """Each imported item lands once under its own `import:` key with no key vector; a
    large import must not dilute the namespace's share of reused keys."""
    seen: list[tuple[str, dict[str, Any]]] = []

    class _Recording:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            seen.append((sql, params))
            return [{"reused_share": 0.5}]

    assert await key_axis_auto("o", "ns", ch=_Recording(), settings_obj=Settings())
    ((sql, params),) = seen
    assert "AND NOT match(memory_key, {import_key:String})" in sql
    assert params["import_key"] == "^import:[0-9a-f]{24}$"


class _Gated(_CH):
    """Answers each probe once `release` is set."""

    def __init__(self, share: float) -> None:
        super().__init__(share)
        self.release = asyncio.Event()

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls += 1
        await self.release.wait()
        return [{"reused_share": self.share}]


@pytest.mark.asyncio
async def test_a_stale_share_decides_at_once_while_one_probe_refreshes_it() -> None:
    """Past the TTL a search is not held for the probe: the cached share decides, and one
    background probe replaces it however many searches read the stale share meanwhile."""
    s, ch = _settings(), _Gated(0.5)
    ms._KEY_AXIS_AUTO.put(("clickhouse", "ns"), (time.monotonic() - 601, 0.03, ""))
    for _ in range(3):
        decided = await asyncio.wait_for(
            key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=s), 1
        )
        assert decided is False
    await asyncio.sleep(0)
    assert ch.calls == 1
    ch.release.set()
    await asyncio.gather(*ms._PROBES._running.values())
    assert ms._KEY_AXIS_AUTO.get(("clickhouse", "ns"))[1] == 0.5
    assert await key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=s) is True
    assert ch.calls == 1


@pytest.mark.asyncio
async def test_concurrent_cold_misses_wait_on_one_probe() -> None:
    s, ch = _settings(), _Gated(0.5)
    searches = [
        asyncio.create_task(key_axis_auto("clickhouse", "cold", ch=ch, settings_obj=s))
        for _ in range(3)
    ]
    await asyncio.sleep(0.01)
    ch.release.set()
    assert await asyncio.gather(*searches) == [True, True, True]
    assert ch.calls == 1


@pytest.mark.asyncio
async def test_the_probe_runs_outside_the_searchs_context() -> None:
    """Every search of the namespace reads the probe's answer: it carries its own tag, the
    org's quota key and tenant key, and no search's deadline. It reads rows the search's
    caller may not be served, so its statement counts in no figure of the search that waits
    on it: the bound bag the ledger row and the `ch` part of `Server-Timing` sum stays at
    zero, while the same summary noted by the search itself counts."""
    from server.core import ch as ch_mod
    from server.core import ch_request_cost, tenant_pool
    from server.core.request_work import RequestWork, bind, http_owner
    from server.transport.http import server_timing_header

    seen: dict[str, Any] = {}
    summary = SimpleNamespace(
        summary={"read_rows": 30204, "read_bytes": 462696, "elapsed_ns": 25_000_000}
    )

    class _Seen(_CH):
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            seen.update(
                quota=ch_mod.quota_key_var.get(),
                tenant=tenant_pool.current_key(),
                tag=ch_mod.current_query_tag(),
                timeout=ch_mod.statement_timeout_var.get(),
            )
            ch_request_cost.note_result_summary(summary)  # as the client does per statement
            return await super().query_all(sql, params)

    bag = RequestWork()
    ch_mod.set_quota_key("clickhouse:alice")
    ch_mod.set_query_tag("memory.search req-1")
    with http_owner({}), bind(bag), ch_mod.statement_timeout(0.5):
        await key_axis_auto("clickhouse", "ns", ch=_Seen(0.5), settings_obj=_settings())
        assert (bag.ch_statements, bag.ch_read_rows, bag.ch_elapsed_ms) == (0, 0, 0.0)
        assert "ch;" not in server_timing_header(40, narrowed=False)
        ch_request_cost.note_result_summary(summary)
        assert bag.ch_statements == 1 and "ch;" in server_timing_header(40, narrowed=False)
    assert ch_mod.current_query_tag() == "memory.search req-1"
    assert seen == {
        "quota": "clickhouse:",
        "tenant": "clickhouse",
        "tag": "memory.key_axis_probe",
        "timeout": 0.0,
    }


@pytest.mark.asyncio
async def test_a_cancelled_search_leaves_the_shared_probe_to_the_others() -> None:
    s, ch = _settings(), _Gated(0.5)
    first = asyncio.create_task(key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=s))
    second = asyncio.create_task(key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=s))
    await asyncio.sleep(0.01)
    first.cancel()
    await asyncio.sleep(0)
    ch.release.set()
    assert await second is True
    assert first.cancelled() and ch.calls == 1


@pytest.mark.asyncio
async def test_each_search_waiting_on_a_failed_probe_names_it() -> None:
    from server.observability import degradations

    async def search() -> list[str]:
        degradations.begin()
        await key_axis_auto("clickhouse", "bad", ch=ch, settings_obj=_settings())
        return [d.split(" (")[0] for d in degradations.current()]

    ch = _CH(None, fail=True)
    assert await asyncio.gather(search(), search()) == [["memory.search: key_axis_dropped"]] * 2
    assert ch.calls == 1


@pytest.mark.asyncio
async def test_a_failed_refresh_keeps_the_share_it_was_to_replace() -> None:
    """A stale share is good enough to decide while the probe runs, so a refusal of that
    probe keeps it, without a note, until the next TTL tries again."""
    from server.observability import degradations

    s, ch = _settings(), _CH(None, fail=True)
    ms._KEY_AXIS_AUTO.put(("clickhouse", "ns"), (time.monotonic() - 601, 0.5, ""))
    assert await key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=s) is True
    await asyncio.gather(*ms._PROBES._running.values())
    degradations.begin()
    assert await key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=s) is True
    assert degradations.current() == [] and ch.calls == 1


@contextmanager
def _caller(read_scope: str) -> Iterator[None]:
    """The caller of a search, with a work bag of its own: a viewer token reading the whole
    namespace, or one pinned to alice and bound to `read_scope` (`own_user`,
    `own_session`)."""
    from server.core.request_work import RequestWork, bind
    from server.identity.domain.read_scope import ReadFilters, read_filters_bound
    from tests.unit.principals import acting_as, principal

    if read_scope == "namespace":
        with acting_as(principal("viewer")), bind(RequestWork()):
            yield
        return
    auth = principal("viewer", read_scope=read_scope, read_user_id="alice")
    bound = ReadFilters(read_scope, "alice", "s1" if read_scope == "own_session" else None)
    with acting_as(auth), read_filters_bound(auth, bound), bind(RequestWork()):
        yield


async def _labelled(
    monkeypatch: pytest.MonkeyPatch, scopes: dict[str, Any], ns: str = "ns"
) -> SearchQuery:
    """`_q(ns)` as a search loads it: every `label_scope.scope` of the request answers the
    scope `scopes` holds for its one target."""
    from server.core import label_scope
    from server.memory.app.retrieval.label import labelled

    async def load(org: str, targets: Any) -> Any:
        (target,) = targets
        return scopes[target]

    monkeypatch.setattr(label_scope, "_loader", load)
    return await labelled(_q(ns))


def _reply(namespaces: list[str], s: Any) -> dict[str, Any]:
    """The `retrieval_work` the search's reply carries for the key axis over `namespaces`."""
    from server.memory.app.search.assemble import _ledger_key_axis

    ctx = SimpleNamespace(all_hits=[], actual_work={}, namespaces=namespaces)
    _ledger_key_axis(ctx, SimpleNamespace(key_axis=None, org="clickhouse"), s)
    return ctx.actual_work


@pytest.mark.asyncio
async def test_the_reply_names_the_decision_and_never_the_share() -> None:
    """The probe's share counts every live row of the namespace, rows the caller is not
    served included. The reply's `retrieval_work` names which way the key axis went and not
    the share, which a caller who writes keys could read to count the keys it may not read.
    Fails when the reply carries the share."""
    s = _settings()
    ms._KEY_AXIS_AUTO.put(("clickhouse", "ns"), (time.monotonic(), 0.0613, ""), fresh_s=600)
    with _caller("namespace"):
        assert await resolve_key_axis(_q("ns"), ch=_CH(None), settings_obj=s) is False
        assert _reply(["ns"], s) == {"key_axis": "off"}
    s.memory_search_key_axis_auto_reuse_share = 0.05
    with _caller("namespace"):
        assert await resolve_key_axis(_q("ns"), ch=_CH(None), settings_obj=s) is True
        assert _reply(["ns"], s) == {"key_axis": "on"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_scope", "unheld"),
    [("own_user", ()), ("own_session", ()), ("namespace", ("acme:people-1",))],
    ids=["own-user", "own-session", "removal-not-held"],
)
async def test_a_caller_whose_read_hides_rows_of_the_namespace_decides_off_and_starts_no_probe(
    monkeypatch: pytest.MonkeyPatch, read_scope: str, unheld: tuple[str, ...]
) -> None:
    """A caller bound below the namespace, or one whose label scope leaves out rows of the
    namespace itself, is decided off with no probe, whatever the probe would say or has
    said: a row it cannot read could move the share across the threshold, so a writer who
    holds the share there would learn from the decision whether such a row holds a key it
    writes. The reply names the decision it took. Fails when the probe decides for it."""
    from server.core.label_scope import LabelScope

    s, ch = _settings(), _CH(0.9)
    scope = LabelScope(targets=("ns",), unheld={"ns": unheld} if unheld else {})
    with _caller(read_scope):
        q = await _labelled(monkeypatch, {"ns": scope})
        assert await resolve_key_axis(q, ch=ch, settings_obj=s) is False
        assert ch.calls == 0 and ms._PROBES._running == {}
        ms._KEY_AXIS_AUTO.put(("clickhouse", "ns"), (time.monotonic(), 0.9, ""), fresh_s=600)
        assert await resolve_key_axis(q, ch=ch, settings_obj=s) is False
        assert _reply(["ns"], s) == {"key_axis": "off"}
    assert ch.calls == 0


@pytest.mark.asyncio
async def test_a_reader_of_every_row_keeps_the_probes_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller who reads the whole namespace and every row of it is decided by the probe,
    which counts only rows that caller reads, whatever else its label scope lets in: here
    the label sets of the namespace's derived shadow. Fails when the fixed decision reaches
    a reader the probe could not mislead."""
    from server.core.label_scope import LabelScope

    s, ch = _settings(), _CH(0.9)
    scope = LabelScope(targets=("ns",), shadows={"ns~derived": (7,)})
    with _caller("namespace"):
        q = await _labelled(monkeypatch, {"ns": scope})
        assert await resolve_key_axis(q, ch=ch, settings_obj=s) is True
        assert _reply(["ns"], s) == {"key_axis": "on"}
    assert ch.calls == 1


@pytest.mark.asyncio
async def test_a_search_whose_namespaces_decide_differently_reports_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A whole reader searches two namespaces with a share of 0.9 each: it reads every row
    of `first`, which ranks on the key axis, while its labels leave rows of `second` out,
    which ranks off. The reply names `off`, the decision of the namespace that ranked
    without the axis, and names what the legs took, not what the cache says once the
    threshold moves before the reply. Fails when the reply names one namespace's decision
    for both, or decides again when it answers."""
    from server.core.label_scope import LabelScope

    s = _settings()
    scopes = {
        "first": LabelScope(targets=("first",)),
        "second": LabelScope(targets=("second",), unheld={"second": ("acme:people-1",)}),
    }
    for ns in scopes:
        ms._KEY_AXIS_AUTO.put(("clickhouse", ns), (time.monotonic(), 0.9, ""), fresh_s=600)
    with _caller("namespace"):
        first = await _labelled(monkeypatch, scopes, "first")
        second = await _labelled(monkeypatch, scopes, "second")
        assert await resolve_key_axis(first, ch=_CH(None), settings_obj=s) is True
        assert await resolve_key_axis(second, ch=_CH(None), settings_obj=s) is False
        assert _reply(["first", "second"], s) == {"key_axis": "off"}
        s.memory_search_key_axis_auto_reuse_share = 0.95
        assert _reply(["first"], s) == {"key_axis": "on"}


def test_a_namespace_one_leg_ranked_off_stays_off() -> None:
    """Two legs of one search over the same namespace that decide differently leave it off,
    and a search no leg of which noted a decision names none under auto. Fails when a later
    note replaces an earlier one, or when the reply names a decision no leg took."""
    from server.core import request_work
    from server.core.request_work import RequestWork, bind

    with bind(RequestWork()):
        assert _reply(["ns"], _settings()) == {}
        request_work.note_key_axis("ns", False)
        request_work.note_key_axis("ns", True)
        assert request_work.key_axis_taken() == {"ns": False}
        assert _reply(["ns"], _settings()) == {"key_axis": "off"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ranked", "share", "answered", "named"),
    [("auto", 0.0613, "on", "off"), ("on", 0.0613, "off", "on")],
    ids=["auto-then-on", "on-then-off"],
)
async def test_a_mode_changed_between_the_legs_and_the_reply_leaves_the_reply_alone(
    ranked: str, share: float, answered: str, named: str
) -> None:
    """The legs rank under one mode and the setting moves before the reply. The reply names
    what the legs took. Fails when the reply reads the mode again."""
    s = _settings()
    s.memory_search_key_axis = ranked
    ms._KEY_AXIS_AUTO.put(("clickhouse", "ns"), (time.monotonic(), share, ""), fresh_s=600)
    with _caller("namespace"):
        await resolve_key_axis(_q("ns"), ch=_CH(None), settings_obj=s)
        s.memory_search_key_axis = answered
        assert _reply(["ns"], s) == {"key_axis": named}
