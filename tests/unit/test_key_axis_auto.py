"""The key axis is on, off, or decided per
namespace from key reuse; the request still wins; the probe is cached."""

from __future__ import annotations

import asyncio
import time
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
    assert ms.key_axis_auto_cached("clickhouse", "kcurve", s) is False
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
    assert ms.key_axis_auto_cached("clickhouse", "bad", s) is False


@pytest.mark.asyncio
async def test_a_changed_threshold_applies_to_the_cached_share() -> None:
    """The probe's share is cached, not its decision: a live threshold change
    moves the key axis without waiting out the TTL or probing again."""
    s = _settings()
    ch = _CH(0.06)
    assert await key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=s) is False
    s.memory_search_key_axis_auto_reuse_share = 0.05
    assert await key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=s) is True
    assert ms.key_axis_auto_cached("clickhouse", "ns", s) is True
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
    assert ms.key_axis_auto_cached("clickhouse", "ns", s) is True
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
    org's quota key and no search's deadline."""
    from server.core import ch as ch_mod

    seen: dict[str, Any] = {}

    class _Seen(_CH):
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            seen.update(
                quota=ch_mod.quota_key_var.get(),
                tag=ch_mod.current_query_tag(),
                timeout=ch_mod.statement_timeout_var.get(),
            )
            return await super().query_all(sql, params)

    ch_mod.set_quota_key("clickhouse:alice")
    ch_mod.set_query_tag("memory.search req-1")
    with ch_mod.statement_timeout(0.5):
        await key_axis_auto("clickhouse", "ns", ch=_Seen(0.5), settings_obj=_settings())
    assert ch_mod.current_query_tag() == "memory.search req-1"
    assert seen == {"quota": "clickhouse:", "tag": "memory.key_axis_probe", "timeout": 0.0}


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


def test_the_reply_names_the_decision_and_never_the_share() -> None:
    """The probe's share counts every live row of the namespace, rows the caller is not
    served included (another user's under an `own_user` token, a row its labels hide). The
    reply's `retrieval_work` names which way the key axis went and not the share, which
    a caller who writes keys could read to count the keys it may not read. Fails when the
    reply carries the share."""
    from server.memory.app.search.assemble import _ledger_key_axis

    s = _settings()
    ms._KEY_AXIS_AUTO.put(("clickhouse", "ns"), (time.monotonic(), 0.0613, ""), fresh_s=600)
    ctx = SimpleNamespace(all_hits=[], actual_work={}, namespaces=["ns"])
    _ledger_key_axis(ctx, SimpleNamespace(key_axis=None, org="clickhouse"), s)
    assert ctx.actual_work == {"key_axis": "off"}
    s.memory_search_key_axis_auto_reuse_share = 0.05
    _ledger_key_axis(ctx, SimpleNamespace(key_axis=None, org="clickhouse"), s)
    assert ctx.actual_work == {"key_axis": "on"}


@pytest.mark.asyncio
async def test_the_probe_counts_in_no_figure_of_the_search_that_waits_on_it() -> None:
    """The first search of a namespace waits on the probe, which reads rows its caller may
    not be served. The probe's statement counts in no `ch` part of that search's
    `Server-Timing` (the bound bag) and carries no request id, in `log_comment` or
    `query_id`, that would join it to the request's ledger row. The same summary noted by
    the search itself does count. Fails when the probe runs in the search's context."""
    from server.core import ch as ch_mod
    from server.core import ch_request_cost
    from server.core.request_work import RequestWork, bind, http_owner
    from server.transport.http import server_timing_header

    sent: list[dict[str, Any]] = []
    summary = SimpleNamespace(
        summary={"read_rows": 30204, "read_bytes": 462696, "elapsed_ns": 25_000_000}
    )

    class _Summed(_CH):
        async def query_all(
            self, sql: str, params: dict[str, Any] | None = None
        ) -> list[dict[str, Any]]:
            sent.append(ch_mod.statement_settings(sql))
            ch_request_cost.note_result_summary(summary)  # as the client does per statement
            return await super().query_all(sql, params)

    bag = RequestWork()
    with http_owner({}), bind(bag), ch_mod.query_tag("memory.search req-123"):
        ch = _Summed(0.5)
        assert await key_axis_auto("clickhouse", "ns", ch=ch, settings_obj=_settings()) is True
        assert ch.calls == 1
        assert (bag.ch_statements, bag.ch_read_rows, bag.ch_elapsed_ms) == (0, 0, 0.0)
        assert "ch;" not in server_timing_header(40, narrowed=False)
        ch_request_cost.note_result_summary(summary)
        assert bag.ch_statements == 1 and "ch;" in server_timing_header(40, narrowed=False)
    ((settings_sent,),) = [sent]
    assert settings_sent["log_comment"] == "memory.key_axis_probe"
    assert "req-123" not in str(settings_sent.get("query_id") or "")
