"""A dependency outage holds a background pass without charging its items
(`server.knowledge.app.dependency_holds`): the shared and per-service holds and their
backoff, how each dependency is confirmed down (`server.knowledge.app.dependency_checks`),
and what a source sync turn does with a failure that names a dependency."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import logging
import math
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.clients import linear
from server.clients._vendor import NotFound, Unreachable, VendorError
from server.core import leases
from server.knowledge.app import (
    dependency_checks,
    dependency_holds,
    extractors,
    ingest_jobs,
    source_probes,
    source_sync,
    writes,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.in_flight import InFlight
from server.knowledge.domain import failures, job_routes
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    items_from_config,
    sync_of_state,
    sync_shown,
)
from server.knowledge.store import ingestions
from server.knowledge.workers import ingest as ingest_worker
from server.workers import pass_context, registry, supervisor
from tests.unit.held_routes_fake import held_out
from tests.unit.test_embedding_worker_batching import _stubs as memory_stubs
from tests.unit.test_embedding_worker_batching import _unavailable as memory_unavailable
from tests.unit.test_embedding_worker_batching import stub_store as stub_store  # the fixture
from tests.unit.test_embedding_worker_fence import worker_env as worker_env  # stub_store's
from tests.unit.test_knowledge_source_sync import (
    DOCS,
    PDF,
    SLIDES,
    _detail,
    _file,
    _source,
    _uri,
    _World,
)
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

# ---- the shared holds -----------------------------------------------------------

_EPOCH = datetime(2030, 1, 1, tzinfo=UTC)


class _Clock:
    """The holds' clock, moved by the test."""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> datetime:
        return _EPOCH + timedelta(seconds=self.t)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(dependency_holds, "utc_now", c)
    return c


def test_a_shared_hold_doubles_on_renewal_and_keeps_its_start(clock: _Clock) -> None:
    first = dependency_holds.hold_shared("embedder")
    clock.t += first.backoff_s
    second = dependency_holds.hold_shared("embedder")
    assert (first.backoff_s, second.backoff_s) == (30.0, 60.0)
    assert second.since == first.since and second.until > first.until
    assert dependency_holds.held_shared() == second


def test_an_outage_confirmed_again_while_its_hold_runs_keeps_that_hold(clock: _Clock) -> None:
    """Concurrent jobs and turns of one process each confirm the same outage: the hold
    stands, and its backoff doubles once per renewal, not once per confirmation."""
    first = dependency_holds.hold_shared("store")
    clock.t += 10
    assert dependency_holds.hold_shared("store") == dependency_holds.hold_shared("store") == first
    clock.t += 20
    assert dependency_holds.hold_shared("store").backoff_s == 60.0


def test_a_hold_after_an_answer_shows_its_own_end(clock: _Clock) -> None:
    dependency_holds.hold_shared("embedder")
    clock.t += 30
    dependency_holds.hold_shared("embedder")  # 60 s, until t=90
    dependency_holds.answered("embedder")
    clock.t += 1
    fresh = dependency_holds.hold_shared("embedder")
    assert fresh.backoff_s == failures.HOLD_FIRST_S
    assert dependency_holds.held_shared() == fresh
    clock.t += failures.HOLD_FIRST_S
    assert dependency_holds.held_shared() is None, "no older, longer end outlives it"


def test_a_hold_that_ended_long_ago_was_another_outage(clock: _Clock) -> None:
    """A process that never sees the dependency answer (no item it handles exercises it)
    starts the next outage's backoff over, with its own start."""
    first = dependency_holds.hold_shared("store")
    clock.t += first.backoff_s + failures.HOLD_MAX_S + 1
    later = dependency_holds.hold_shared("store")
    assert later.backoff_s == failures.HOLD_FIRST_S and later.since > first.since


def test_an_upstream_hold_that_ended_long_ago_was_another_outage(clock: _Clock) -> None:
    """A source's stored upstream hold doubles while the outage lasts, and one that ended
    more than `HOLD_MAX_S` before starts the backoff over with its own start."""
    first = dependency_holds.renew_upstream(None)
    clock.t += first.backoff_s + failures.HOLD_MAX_S
    renewed = dependency_holds.renew_upstream(first)
    assert (renewed.backoff_s, renewed.since) == (2 * failures.HOLD_FIRST_S, first.since)
    clock.t += renewed.backoff_s + failures.HOLD_MAX_S + 1
    later = dependency_holds.renew_upstream(renewed)
    assert later.backoff_s == failures.HOLD_FIRST_S and later.since > first.since


def test_the_held_shared_dependency_is_the_one_held_longest(clock: _Clock) -> None:
    clock.t += dependency_holds.hold_shared("store").backoff_s
    dependency_holds.hold_shared("store")  # 60 s
    dependency_holds.hold_shared("embedder")  # 30 s
    held = dependency_holds.held_shared()
    assert held is not None and held.dependency == "store"


def test_a_shared_hold_is_logged_once_where_it_starts(
    clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """One line per hold the process starts, not per job or turn that confirms it."""
    with caplog.at_level(logging.INFO, logger=dependency_holds.__name__):
        first = dependency_holds.hold_shared("embedder")
        dependency_holds.hold_shared("embedder")  # confirmed again while it runs
        clock.t += first.backoff_s
        dependency_holds.hold_shared("embedder")  # renewed once it ended
    assert [r.levelno for r in caplog.records] == [logging.WARNING, logging.INFO]


def test_an_answer_ends_a_hold_and_starts_its_backoff_over(clock: _Clock) -> None:
    before = clock()
    clock.t += dependency_holds.hold_shared("embedder").backoff_s
    dependency_holds.hold_shared("embedder")
    assert not dependency_holds.recovered_since(None)
    clock.t += 1
    dependency_holds.answered("embedder", "store")
    assert dependency_holds.held_shared() is None
    assert dependency_holds.recovered_since(None) == {"embedder"}
    assert dependency_holds.recovered_since(before) == {"embedder"}
    assert not dependency_holds.recovered_since(clock() + timedelta(seconds=1))
    assert dependency_holds.hold_shared("embedder").backoff_s == failures.HOLD_FIRST_S


def test_an_extractor_service_s_hold_is_its_own_and_renews_as_a_shared_one(
    clock: _Clock, caplog: pytest.LogCaptureFixture
) -> None:
    """A service's hold doubles, keeps its start and is logged once per hold, as a shared
    one is; it holds no pass and no other service, and its answer ends it alone and
    counts as the extractors' recovery."""
    with caplog.at_level(logging.INFO, logger=dependency_holds.__name__):
        first = dependency_holds.hold_service("http://pdf")
        assert dependency_holds.hold_service("http://pdf") == first
        clock.t += first.backoff_s
        second = dependency_holds.hold_service("http://pdf")
    assert [r.levelno for r in caplog.records] == [logging.WARNING, logging.INFO]
    assert (second.dependency, second.backoff_s, second.since) == ("extractor", 60.0, first.since)
    assert dependency_holds.service_held("http://pdf") == second
    assert dependency_holds.service_held("http://docx") is None
    assert dependency_holds.held_shared() is None, "no pass is held"
    dependency_holds.service_answered("http://docx")
    assert not dependency_holds.recovered_since(None), "a service never held recovers nothing"
    dependency_holds.service_answered("http://pdf")
    assert dependency_holds.service_held("http://pdf") is None
    assert dependency_holds.recovered_since(None) == {"extractor"}


def test_an_answer_of_a_dependency_never_held_records_no_recovery() -> None:
    dependency_holds.answered("store")
    assert not dependency_holds.recovered_since(None)


def test_an_upstream_hold_is_the_caller_s_and_holds_no_pass() -> None:
    first = dependency_holds.renew_upstream(None)
    second = dependency_holds.renew_upstream(first)
    assert (first.backoff_s, second.backoff_s) == (30.0, 60.0) and second.since == first.since
    assert dependency_holds.held_shared() is None
    assert dependency_holds.renew_upstream(None).backoff_s == 30.0, "nothing kept here"
    assert set(second.record()) == {"dependency", "since", "until", "backoff_s"}


# ---- confirming a dependency down -------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "down"), [(True, False), (False, True), (RuntimeError("refused"), True)]
)
def test_the_store_is_down_when_it_does_not_answer_its_check(
    monkeypatch: pytest.MonkeyPatch, answer: Any, down: bool
) -> None:
    async def answers() -> bool:
        if isinstance(answer, Exception):
            raise answer
        return bool(answer)

    monkeypatch.setattr(dependency_checks, "_stores_answer", answers)
    assert asyncio.run(dependency_checks.down("store")) is down


def test_a_store_that_answers_past_the_check_s_deadline_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def slow() -> bool:
        await asyncio.sleep(1)
        return True

    monkeypatch.setattr(dependency_checks, "_stores_answer", slow)
    monkeypatch.setattr(dependency_checks, "_STORE_CHECK_S", 0.01)
    assert asyncio.run(dependency_checks.down("store"))


@pytest.mark.parametrize(
    ("ch", "authority", "pg_answers", "bucket", "answers"),
    [
        (True, "clickhouse", False, True, True),
        (False, "clickhouse", True, True, False),
        (True, "postgres", True, True, True),
        (True, "postgres", False, True, False),
        (True, "clickhouse", True, False, False),
    ],
    ids=["clickhouse", "clickhouse-down", "postgres", "postgres-down", "bucket-down"],
)
def test_the_store_check_asks_each_store_a_knowledge_write_reaches(
    monkeypatch: pytest.MonkeyPatch,
    ch: bool,
    authority: str,
    pg_answers: bool,
    bucket: bool,
    answers: bool,
) -> None:
    """ClickHouse, Postgres when it is the authority, and the document bucket: a bucket
    outage holds the pass as a ClickHouse one does."""
    from server.core import object_store, pg

    def answer(value: bool) -> Any:
        async def asked() -> bool:
            return value

        return asked

    monkeypatch.setattr(dependency_checks, "clickhouse_answers", answer(ch))
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg, "answers", answer(pg_answers))
    monkeypatch.setattr(object_store, "answers", answer(bucket))
    assert asyncio.run(dependency_checks._stores_answer()) is answers
    assert asyncio.run(dependency_checks.down("store")) is not answers


def test_a_store_that_answers_its_check_ends_the_store_s_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def answers() -> bool:
        return True

    monkeypatch.setattr(dependency_checks, "_stores_answer", answers)
    dependency_holds.hold_shared("store")
    assert not asyncio.run(dependency_checks.down("store"))
    assert dependency_holds.held_shared() is None
    assert dependency_holds.recovered_since(None) == {"store"}


@pytest.mark.parametrize(
    ("bucket", "listing", "answers"),
    [("", None, True), ("originals", None, True), ("originals", "refused", False)],
    ids=["no-bucket", "answers", "refuses"],
)
def test_the_bucket_answers_a_one_key_listing(
    monkeypatch: pytest.MonkeyPatch,
    settings_override: Any,
    bucket: str,
    listing: str | None,
    answers: bool,
) -> None:
    from server.core import object_store

    settings_override(document_s3_bucket=bucket)
    listed: list[tuple[str, str, int]] = []

    async def list_page(b: str, prefix: str, *, max_keys: int = 1000, **_: Any) -> Any:
        listed.append((b, prefix, max_keys))
        if listing:
            raise object_store.ObjectStoreError(listing, operation="list")
        return object_store.Page([], False, datetime.now(UTC))

    monkeypatch.setattr(object_store, "list_page", list_page)
    assert asyncio.run(object_store.answers()) is answers
    assert listed == ([(bucket, object_store.root_prefix(), 1)] if bucket else [])


@pytest.mark.parametrize(("value", "answers"), [(1, True), (None, False), (RuntimeError(), False)])
def test_postgres_answers_a_trivial_query(
    monkeypatch: pytest.MonkeyPatch, value: Any, answers: bool
) -> None:
    from server.core import pg

    async def fetchval(sql: str) -> Any:
        assert sql == "SELECT 1"
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(pg, "fetchval", fetchval)
    assert asyncio.run(pg.answers()) is answers


@pytest.mark.parametrize(
    ("answer", "down"), [(True, False), (False, True), (RuntimeError("no probe"), True)]
)
def test_the_embedder_is_down_when_its_probe_goes_unanswered(
    monkeypatch: pytest.MonkeyPatch, answer: Any, down: bool
) -> None:
    from server.embedding import outage

    async def probe(self: Any, embedder: Any) -> bool:
        if isinstance(answer, Exception):
            raise answer
        return bool(answer)

    monkeypatch.setattr(outage.Outage, "probe", probe)
    monkeypatch.setattr("server.embedding.get_embedder", lambda: object())
    assert asyncio.run(dependency_checks.down("embedder")) is down


def test_down_refuses_an_extractor_which_is_asked_by_its_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`down` checks the embedder, the stores and the upstream; an extractor service is
    asked by its URL (`services_down`), so a call naming `extractor` raises before any
    probe, never read as down nor as the embedder's answer."""
    from server.embedding import outage

    async def probe(self: Any, embedder: Any) -> bool:
        raise AssertionError("no probe of the embedder for an extractor")

    monkeypatch.setattr(outage.Outage, "probe", probe)
    with pytest.raises(ValueError, match="asked by its URL"):
        asyncio.run(dependency_checks.down("extractor"))


def _refused_key() -> BaseException:
    from server.clients._http_errors import CredentialsRefused

    return CredentialsRefused("HTTP 401")


def _calls_off() -> BaseException:
    from server.llm import customer

    return customer.ModelCallsDisabled("the org's model calls are off")


@pytest.mark.parametrize("refusal", [_calls_off(), _refused_key()], ids=["org-hold", "key"])
def test_an_embedder_probe_refused_for_one_org_holds_nothing(
    monkeypatch: pytest.MonkeyPatch, refusal: BaseException
) -> None:
    """One org's model-call switch, identity or key is that org's state: its item is
    charged as before, and no hold pauses every other org's work, nor ends one."""
    from server.embedding import outage

    async def probe(self: Any, embedder: Any) -> bool:
        raise refusal

    monkeypatch.setattr(outage.Outage, "probe", probe)
    monkeypatch.setattr("server.embedding.get_embedder", lambda: object())
    assert not asyncio.run(dependency_checks.down("embedder"))
    assert dependency_holds.held_shared() is None
    held = dependency_holds.hold_shared("embedder")
    assert not asyncio.run(dependency_checks.down("embedder"))
    assert dependency_holds.held_shared() == held, "an org's refusal is no answer"


@pytest.mark.parametrize(
    ("answer", "down"),
    [(True, set()), (False, {"http://pdf"}), (RuntimeError("unread"), {"http://pdf"})],
)
def test_an_extractor_service_is_down_when_it_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, answer: Any, down: set[str]
) -> None:
    """Only the services the failures came from are asked; a check that raises counts
    them down, and its type is logged."""
    asked: list[Any] = []

    async def answers(services: Any, **_: Any) -> dict[str, bool]:
        asked.append(set(services))
        if isinstance(answer, Exception):
            raise answer
        return dict.fromkeys(services, bool(answer))

    monkeypatch.setattr(extractors, "answers", answers)
    with caplog.at_level(logging.WARNING, logger=dependency_checks.__name__):
        assert asyncio.run(dependency_checks.services_down({"http://pdf", ""})) == down
    assert asked == [{"http://pdf"}], "the service the failure came from"
    raised = isinstance(answer, Exception)
    assert [r.getMessage() for r in caplog.records] == (
        ["knowledge passes: the extractor check raised RuntimeError; counted down"]
        if raised
        else []
    )


def test_no_extractor_service_is_asked_when_no_failure_names_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def answers(services: Any, **_: Any) -> dict[str, bool]:
        raise AssertionError("nothing to ask")

    monkeypatch.setattr(extractors, "answers", answers)
    assert asyncio.run(dependency_checks.services_down({""})) == frozenset()
    assert asyncio.run(dependency_checks.services_down(())) == frozenset()


def test_one_extractor_service_answering_ends_no_other_service_s_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each service's hold is its own: a check asks only the services that failed, and a
    service's answer, at a check or by serving an extraction, ends its own hold alone."""
    up = {"http://pdf": False, "http://docx": False}

    async def answers(services: Any, **_: Any) -> dict[str, bool]:
        return {u: up[u] for u in services}

    monkeypatch.setattr(extractors, "answers", answers)
    assert asyncio.run(dependency_checks.services_down(set(up))) == set(up)
    pdf, docx = (dependency_holds.hold_service(u) for u in up)
    up["http://docx"] = True
    assert asyncio.run(dependency_checks.services_down({"http://docx"})) == frozenset()
    assert dependency_holds.service_held("http://docx") is None
    assert dependency_holds.service_held("http://pdf") == pdf and docx.dependency == "extractor"
    dependency_holds.service_answered("http://pdf")  # it served an extraction
    assert dependency_holds.service_held("http://pdf") is None


def test_a_recovery_another_service_s_hold_deferred_is_recorded_once_that_hold_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The PDF route answered while the Word route's hold ran: no recovery yet. The Word
    route is never asked again, and its hold runs out: the next read records the
    extractors' recovery, so the source that holds files given up on an extractor asks
    for their retry."""
    dependency_holds.hold_service("http://pdf")
    docx = dependency_holds.hold_service("http://docx")
    dependency_holds.service_answered("http://pdf")
    assert dependency_holds.recovered_since(None) == frozenset()
    ended = docx.until + timedelta(seconds=1)
    monkeypatch.setattr(dependency_holds, "utc_now", lambda: ended)
    assert dependency_holds.recovered_since(docx.until) == {"extractor"}
    assert dependency_holds.recovered_since(None) == {"extractor"}, "recorded once, kept"


def test_a_shared_check_that_raises_is_down_and_logs_its_type(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def raises() -> bool:
        raise RuntimeError("unread")

    monkeypatch.setattr(dependency_checks, "_stores_answer", raises)
    with caplog.at_level(logging.WARNING, logger=dependency_checks.__name__):
        assert asyncio.run(dependency_checks.down("store"))
    assert [r.getMessage() for r in caplog.records] == [
        "knowledge passes: the store check raised RuntimeError; counted down"
    ]


def test_an_extractor_check_reads_the_services_named_past_their_cache(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    """A route down or misconfigured does not make a healthy service's failure an outage:
    the check reads the services named, each past the minute's cache, and no other."""
    settings_override(
        document_extractor_url="http://default",
        document_extractors_json='{"pdf": "http://pdf"}',
    )
    read: list[str] = []

    async def capabilities(url: str) -> Any:
        read.append(url)
        assert url not in extractors._declared, "read past the cache"
        if url == "http://pdf":
            raise extractors.ExtractorUnavailable("the extractor is unreachable", url=url)
        return None

    monkeypatch.setattr(extractors, "capabilities", capabilities)
    extractors._declared["http://default"] = (float("inf"), None)  # type: ignore[assignment]
    assert asyncio.run(extractors.answers({"http://default", ""}, timeout_s=5)) == {
        "http://default": True
    }
    assert asyncio.run(extractors.answers({"http://pdf"}, timeout_s=5)) == {"http://pdf": False}
    assert asyncio.run(extractors.answers(set(), timeout_s=5)) == {}, "none named: none asked"
    assert read == ["http://default", "http://pdf"]


@pytest.mark.parametrize(
    ("failure", "down"),
    [
        (VendorError("bad gateway", status=502), True),
        (Unreachable("no answer"), True),
        # An answer the probe could not use: the upstream answered.
        (VendorError("body is not JSON"), False),
        (NotFound("not shared", status=404), False),
        (linear.LinearError("project p", "http_503", status=503), True),
        (linear.LinearError("project p", "unreachable"), True),
        (linear.LinearError("project p", "no_project"), False),
        (linear.NotFound("project p", "not_found", status=400), False),
    ],
)
def test_a_probe_refusal_is_an_outage_only_when_the_upstream_did_not_answer(
    failure: Exception, down: bool
) -> None:
    """The clients' failures a probe answers with its refusal: a 5xx or no answer at all,
    which a client raises for a timeout or a failed connection too, is no answer."""
    assert source_probes._no_answer(failure) is down


@pytest.mark.parametrize(
    ("failure", "down"),
    [
        (VendorError("bad gateway", status=502), True),
        (Unreachable("no answer"), True),
        (VendorError("body is not JSON"), False),
        (NotFound("not shared", status=404), False),
    ],
)
def test_a_chat_probe_s_refusal_says_whether_the_upstream_answered(
    failure: VendorError, down: bool
) -> None:
    """The chat source's probe builds its refusal in a helper (`_slack_refusal`): the
    flag set there, not the exception chain, says whether the upstream answered, and a
    rate limit is an answer."""
    from server.clients import slack

    refusal = source_probes._slack_refusal(failure)
    assert isinstance(refusal, source_probes.SourceUnreachable)
    assert refusal.unanswered is down
    limited = source_probes._slack_refusal(slack.Throttled("slow down", retry_after_s=5))
    assert isinstance(limited, source_probes.SourceUnreachable) and not limited.unanswered


def _upstream(monkeypatch: pytest.MonkeyPatch, credential: str, probe: Any) -> None:
    monkeypatch.setattr(source_ops, "credential_of", lambda src, **_: credential)

    async def config(src: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(source_ops, "probe_config", config)
    monkeypatch.setattr(source_probes, "probe", probe)


def _raises(e: BaseException, cause: BaseException | None = None) -> Any:
    async def probe(*a: Any, **k: Any) -> Any:
        raise e from cause

    return probe


def _no_answer() -> source_probes.SourceUnreachable:
    return source_probes.SourceUnreachable("no answer", unanswered=True)


@pytest.mark.parametrize(
    ("credential", "probe", "down"),
    [
        ("key", _raises(_no_answer()), True),
        ("key", _raises(source_probes.SourceUnreachable("not found")), False),
        # The flag decides, never the failure the refusal was raised from.
        ("key", _raises(source_probes.SourceUnreachable("answered"), TimeoutError()), False),
        ("key", _raises(source_probes.CredentialRefused("refused")), False),
        ("key", _raises(RuntimeError("the probe broke")), False),
        ("", _raises(_no_answer()), False),
    ],
    ids=["no-answer", "answered", "chain-not-read", "refused", "broken", "no-credential"],
)
def test_the_upstream_is_down_only_when_its_probe_gets_no_answer(
    monkeypatch: pytest.MonkeyPatch, credential: str, probe: Any, down: bool
) -> None:
    _upstream(monkeypatch, credential, probe)
    assert asyncio.run(dependency_checks.down("upstream", src=_source())) is down


def test_an_upstream_with_no_source_or_no_probe_of_its_kind_is_not_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _upstream(monkeypatch, "key", _raises(_no_answer()))
    assert not asyncio.run(dependency_checks.down("upstream"))
    monkeypatch.setattr(source_probes, "PROBES", {})
    assert not asyncio.run(dependency_checks.down("upstream", src=_source()))


def _probed(monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource, credential: str) -> bool:
    """`down("upstream")` for `src` through its kind's own probe, with `credential`."""
    monkeypatch.setattr(source_ops, "credential_of", lambda src, **_: credential)

    async def config(src: KnowledgeSource) -> dict[str, Any]:
        return dict(src.config)

    monkeypatch.setattr(source_ops, "probe_config", config)
    return asyncio.run(dependency_checks.down("upstream", src=src))


def _tracker_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route", request=request)


@pytest.mark.usefixtures("draw_scope")
@pytest.mark.parametrize(
    ("answer", "down"),
    [
        (lambda request: httpx.Response(503), True),
        (_tracker_error, True),
        (
            lambda request: httpx.Response(
                400, json={"errors": [{"message": "Entity not found"}], "data": None}
            ),
            False,
        ),
    ],
    ids=["5xx", "no-answer", "not-found"],
)
def test_a_tracker_probe_s_5xx_or_no_answer_confirms_the_upstream_down(
    monkeypatch: pytest.MonkeyPatch, answer: Any, down: bool
) -> None:
    """The tracker's probe reads its projects together: the refusal it raises names the
    failure that group of reads held."""
    from tests.unit.test_linear_probe import CONFIG, KEY
    from tests.unit.test_linear_probe import _install as tracker_answers

    tracker_answers(monkeypatch, answer)
    src = dataclasses.replace(
        _source(), kind="linear", config=CONFIG, items=items_from_config("linear", CONFIG)
    )
    assert _probed(monkeypatch, src, KEY) is down


@pytest.mark.usefixtures("draw_scope")
@pytest.mark.parametrize(("status", "down"), [(503, True), (404, False)])
def test_a_folder_store_probe_s_5xx_confirms_the_upstream_down(
    monkeypatch: pytest.MonkeyPatch, status: int, down: bool
) -> None:
    from tests.unit.test_gdrive_probe import CONFIG, CREDENTIAL
    from tests.unit.test_gdrive_probe import _install as store_answers

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "tok"})
        return httpx.Response(status)

    store_answers(monkeypatch, answer)
    src = dataclasses.replace(_source(), config=CONFIG, items=items_from_config("gdrive", CONFIG))
    assert _probed(monkeypatch, src, CREDENTIAL) is down


# ---- a sync turn ------------------------------------------------------------------


def _down(monkeypatch: pytest.MonkeyPatch, *deps: str) -> list[str]:
    """`deps` do not answer their check, `extractor` naming every extractor service; every
    other dependency does. Answers the checks asked, in order."""
    asked: list[str] = []

    async def down(dep: str, **_: Any) -> bool:
        asked.append(dep)
        return dep in deps

    async def services_down(urls: Any) -> frozenset[str]:
        asked.append("extractor")
        return frozenset(urls) if "extractor" in deps else frozenset()

    monkeypatch.setattr(dependency_checks, "down", down)
    monkeypatch.setattr(dependency_checks, "services_down", services_down)
    return asked


def _fetched(world: _World, file_id: str) -> int:
    return sum(file_id in r.url.path for r in world.requests)


def _counts(detail: dict[str, Any]) -> dict[str, int]:
    """The failed items by class a reader is shown, counted from the stored waits."""
    counts: dict[str, int] = sync_of_state(detail)["failed_counts"]
    return counts


def _expire_hold(world: _World) -> None:
    detail = _detail(world)
    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    detail["dependency_hold"]["until"] = past
    world.states["decks"]["detail"] = json.dumps(detail)


def test_an_upstream_that_does_not_answer_holds_the_source_and_charges_no_item(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _down(monkeypatch, "upstream")
    world.files = [
        _file("bad1", DOCS, "2026-01-01T00:00:00.000Z"),
        _file("bad2", DOCS, "2026-01-02T00:00:00.000Z"),
    ]
    world.file_answers["bad1"] = world.file_answers["bad2"] = httpx.Response(503)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert asked == ["upstream"], "asked once at the turn's end"
    assert (detail["status"], detail["error"]) == ("dependency_hold", "upstream unavailable")
    hold = detail["dependency_hold"]
    assert (hold["dependency"], hold["backoff_s"]) == ("upstream", failures.HOLD_FIRST_S)
    assert detail["file_waits"] == {}, "no item charged"
    assert _counts(detail) == {"item": 0, "dependency": 0, "queued": 0}
    assert world.states["decks"]["state_value"] == "", "the stamp holds"
    # The hold keeps the source out of the next pass, and the shared ones stay clear. That
    # pass is not idle: the source turns again at the next one, not the idle one after.
    sent = len(world.requests)
    ctx = pass_context.begin(source_sync.WORKER)
    try:
        asyncio.run(source_sync.run_sync())
    finally:
        pass_context.clear()
    assert len(world.requests) == sent and dependency_holds.held_shared() is None
    assert not ctx.idle


def test_a_request_made_after_an_upstream_hold_began_ends_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _down(monkeypatch, "upstream")
    world.files = [_file("bad1", DOCS, "2026-01-01T00:00:00.000Z")]
    world.file_answers["bad1"] = httpx.Response(503)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    detail.update(source_ops._asked(full=False))
    world.states["decks"]["detail"] = json.dumps(detail)
    asyncio.run(source_sync.run_sync())
    assert _fetched(world, "bad1") == 2 and asked == ["upstream", "upstream"]
    # The renewal doubles the stored hold and keeps its start.
    renewed = _detail(world)["dependency_hold"]
    assert renewed["backoff_s"] == 60.0 and renewed["since"] == detail["dependency_hold"]["since"]


def test_a_request_the_held_turn_tried_does_not_end_the_renewed_hold(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The held turn keeps the request it read, and so does its hold (`request_read`): the
    request waiting is that one, so the next pass skips the source, and a request recorded
    after the renewal is another, which ends the hold. The renewal keeps the outage's
    start."""
    asked = _down(monkeypatch, "upstream")
    world.files = [_file("bad1", DOCS, "2026-01-01T00:00:00.000Z")]
    world.file_answers["bad1"] = httpx.Response(503)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    detail.update(source_ops._asked(full=False))
    world.states["decks"]["detail"] = json.dumps(detail)
    asyncio.run(source_sync.run_sync())
    renewed = _detail(world)
    hold = renewed["dependency_hold"]
    assert renewed["requested_at"] == detail["requested_at"], "the held turn keeps it"
    request_at = datetime.fromisoformat(renewed["requested_at"])
    assert datetime.fromisoformat(hold["since"]) < request_at, "made after the outage began"
    asyncio.run(source_sync.run_sync())
    assert _fetched(world, "bad1") == 2 and len(asked) == 2, "the renewed hold skips it"
    renewed.update(source_ops._asked(full=False))
    world.states["decks"]["detail"] = json.dumps(renewed)
    asyncio.run(source_sync.run_sync())
    assert _fetched(world, "bad1") == 3 and len(asked) == 3
    assert _detail(world)["dependency_hold"]["backoff_s"] == 120.0


def test_a_request_recorded_during_the_held_turn_ends_its_hold(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request recorded after the turn read its state, before the turn set the hold, is
    not the one the turn tried: the hold keeps the request the turn read, and the next pass
    gives the source its turn."""
    checks: list[str] = []

    async def down(dep: str, **_: Any) -> bool:
        checks.append(dep)
        if len(checks) == 1:  # a person asks for a sync while the first turn runs
            stored = {**_detail(world), **source_ops._asked(full=False)}
            # a new row: the turn keeps the one it read at its start
            world.states["decks"] = {**world.states["decks"], "detail": json.dumps(stored)}
        return True

    monkeypatch.setattr(dependency_checks, "down", down)
    world.states["decks"] = {"state_value": "", "detail": "{}"}
    world.files = [_file("bad1", DOCS, "2026-01-01T00:00:00.000Z")]
    world.file_answers["bad1"] = httpx.Response(503)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert detail["requested_at"] and detail["dependency_hold"]["request_read"] == ""
    asyncio.run(source_sync.run_sync())
    assert _fetched(world, "bad1") == 2 and len(checks) == 2
    renewed = _detail(world)["dependency_hold"]
    assert renewed["request_read"] == detail["requested_at"], "the request this turn tried"


def _upstream_hold_record() -> dict[str, Any]:
    """An upstream hold set 10 s ago for its first backoff."""
    set_at = datetime.now(UTC) - timedelta(seconds=10)
    until = set_at + timedelta(seconds=failures.HOLD_FIRST_S)
    return dependency_holds.Hold("upstream", set_at, until, failures.HOLD_FIRST_S).record()


def test_a_mirrored_source_s_upstream_hold_skips_it_until_a_request(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirrored source whose upstream did not answer is skipped as a namespace source
    is, from the hold its namespace row keeps, and a request made after the hold began
    gives it its turn."""
    started: list[str] = []

    async def mirrored_turns(sources: list[KnowledgeSource], *_: Any) -> None:
        started.extend(s.name for s in sources)

    monkeypatch.setattr(source_sync, "_mirrored", lambda src: True)
    monkeypatch.setattr(source_sync, "_sync_mirrored", mirrored_turns)
    held = {"status": "dependency_hold", "dependency_hold": _upstream_hold_record()}
    world.states["decks"] = {"state_value": "", "detail": json.dumps(held)}
    ctx = pass_context.begin(source_sync.WORKER)
    try:
        asyncio.run(source_sync.run_sync())
    finally:
        pass_context.clear()
    assert started == [] and not ctx.idle, "skipped, and turned again at the next pass"
    world.states["decks"]["detail"] = json.dumps({**held, **source_ops._asked(full=False)})
    asyncio.run(source_sync.run_sync())
    assert started == ["decks"]


def test_a_mirrored_source_s_readers_see_its_upstream_hold_and_none_of_its_counts() -> None:
    held = _upstream_hold_record()
    detail = {
        "status": "dependency_hold",
        "dependency_hold": held,
        "error": "upstream unavailable",
        "file_waits": {"f1": ["r", 3, "unreachable"], "f2": ["r", 1, "unreachable"]},
    }
    shown = sync_shown(_source(access=MIRRORED_ACCESS), json.dumps(detail))
    assert shown == {"status": "dependency_hold", "dependency_hold": held}


def test_a_hold_and_counts_an_older_build_left_beside_its_own_turn_hold_nothing() -> None:
    """A build that knows no hold or counts rewrites a state's status and waits and keeps
    the keys it does not know: its readers see no hold and the counts of the waits it
    wrote, a pass skips nothing, the next hold starts over, and the stale hold reads as no
    recovery."""
    src = _source()
    detail = {
        "status": "ok",
        "dependency_hold": _upstream_hold_record(),
        "failed_counts": {"item": 0, "dependency": 0, "queued": 4},
        "file_waits": {"f1": ["r", 3, "unreachable"]},
    }
    shown = sync_shown(src, json.dumps(detail))
    assert "dependency_hold" not in shown
    assert shown["failed_counts"] == {"item": 0, "dependency": 1, "queued": 0}
    assert not source_sync._upstream_held(detail, datetime.now(UTC))
    assert source_sync._stored_hold(detail) is None
    clean = source_sync.TurnResult()
    assert source_sync._recovery_request(detail, dict(detail), clean) is None


def test_a_mirrored_turn_keeps_its_upstream_hold_in_the_namespace_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The namespace row a pass reads keeps the upstream hold beside the mirror's row,
    with the request the turn read; a shared hold is the process's, and a turn that set
    none clears it."""
    writes: dict[tuple[str, str], dict[str, Any]] = {}

    async def write_state(org: str, namespace: str, key: str, **kw: Any) -> None:
        writes[(namespace, key)] = kw["detail"]

    monkeypatch.setattr(source_sync.store, "write_state", write_state)
    src = _source()
    held = source_sync.TurnResult(mirror="mirror")
    held.set_dependency_hold(_upstream_hold_record())
    read = {"detail": json.dumps(source_ops._asked(full=False))}
    asyncio.run(source_sync._write_mirrored_state(src, read, held, read, {}))
    row = writes[(src.namespace, src.name)]
    kept = {**held.dependency_hold, "request_read": row["requested_at"]}
    assert (row["status"], row["dependency_hold"]) == ("dependency_hold", kept)
    assert writes[("mirror", src.source_id)]["dependency_hold"] == held.dependency_hold
    stored = {"detail": json.dumps(row)}
    for record in (dependency_holds.hold_shared("store").record(), None):
        turn = source_sync.TurnResult(mirror="mirror")
        if record is not None:
            turn.set_dependency_hold(record)
        asyncio.run(source_sync._write_mirrored_state(src, {}, turn, stored, {}))
        assert "dependency_hold" not in writes[(src.namespace, src.name)]


def test_an_upstream_that_answers_its_check_charges_the_item_with_class_dependency(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _down(monkeypatch)
    world.files = [_file("bad1", DOCS, "2026-01-01T00:00:00.000Z")]
    world.file_answers["bad1"] = httpx.Response(503)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert asked == ["upstream"] and "dependency_hold" not in detail
    assert detail["status"] == "failed" and detail["file_waits"]["bad1"][1:] == [1, "http_503"]
    assert _counts(detail) == {"item": 0, "dependency": 0, "queued": 1}
    for _ in range(failures.GIVE_UP_PASSES - 1):
        asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert detail["status"] == "ok"
    assert _counts(detail) == {"item": 0, "dependency": 1, "queued": 0}


def test_an_answer_the_fetch_cannot_use_is_charged_to_the_item_with_no_check(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store answered a deck's read with a body that is not JSON: the item's own
    failure, not an upstream outage to confirm."""
    asked = _down(monkeypatch, "upstream")
    world.files = [_file("bad1", SLIDES, "2026-01-01T00:00:00.000Z")]
    world.file_answers["bad1"] = httpx.Response(200, text="<html>maintenance</html>")
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert asked == [] and "dependency_hold" not in detail
    assert detail["file_waits"]["bad1"][1:] == [1, "fetch_failed:VendorError"]
    assert failures.reason_class("fetch_failed:VendorError") == "item"


def test_an_item_written_after_a_failure_charges_it_without_a_check(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _down(monkeypatch, "upstream")
    # The failing file is the newer, handled first.
    world.files = [
        _file("bad1", DOCS, "2026-01-02T00:00:00.000Z"),
        _file("doc2", DOCS, "2026-01-01T00:00:00.000Z"),
    ]
    world.file_answers["bad1"] = httpx.Response(503)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert asked == [], "the upstream answered doc2"
    assert detail["file_waits"]["bad1"][1:] == [1, "http_503"]
    assert detail["status"] == "failed" and "dependency_hold" not in detail


def _failing(world: _World, n: int) -> list[str]:
    """`n` files the upstream answers a 5xx for, newest first: listed in the order of the
    ids, which is the order the turn handles them."""
    ids = [f"bad{i}" for i in range(n)]
    world.files = [_file(i, DOCS, f"2026-01-0{9 - k}T00:00:00.000Z") for k, i in enumerate(ids)]
    for i in ids:
        world.file_answers[i] = httpx.Response(503)
    return ids


def test_failures_in_a_row_stop_the_turn_when_their_dependency_is_down(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _down(monkeypatch, "upstream")
    ids = _failing(world, failures.STREAK + 1)
    asyncio.run(source_sync.run_sync())
    assert [_fetched(world, i) for i in ids] == [1] * failures.STREAK + [0]
    assert asked == ["upstream"], "asked once, at the streak"
    detail = _detail(world)
    assert detail["status"] == "dependency_hold" and detail["file_waits"] == {}


def test_failures_in_a_row_whose_dependency_answers_are_charged_and_the_turn_goes_on(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Items that fail on their own at the head of a listing (writes past their deadline,
    say) cost the items after them no turn."""
    asked = _down(monkeypatch)
    ids = _failing(world, failures.STREAK + 1)
    world.files.append(_file("doc9", DOCS, "2026-01-01T00:00:00.000Z"))  # handled last
    asyncio.run(source_sync.run_sync())
    assert [_fetched(world, i) for i in [*ids, "doc9"]] == [1] * (failures.STREAK + 2)
    assert asked == ["upstream"], "asked at the streak; doc9's write charged the last"
    detail = _detail(world)
    assert detail["status"] == "failed" and "dependency_hold" not in detail
    assert {i: w[1:] for i, w in detail["file_waits"].items()} == {i: [1, "http_503"] for i in ids}


def test_a_held_turn_sends_no_more_fetches_in_any_leg() -> None:
    """Once a dependency holds the turn, its own or a shared one another turn or job of the
    process confirmed, no later item is fetched, in this leg or a later one (a chat
    source's next channel), so nothing is checked again: the next turn lists them."""
    from types import SimpleNamespace

    from server.knowledge.app import source_sync_slack

    run: Any = SimpleNamespace(cut_by=lambda: None)
    own = source_sync.TurnResult(streak=failures.STREAK)
    assert not source_sync._fetches_stopped(run, own)
    own.set_dependency_hold(dependency_holds.renew_upstream(None).record())
    assert own.streak == 0 and source_sync._fetches_stopped(run, own)
    legs: Any = SimpleNamespace(stopped=False, result=own)
    assert source_sync_slack._stop_now(legs), "a chat turn's later legs stop too"

    held = dependency_holds.hold_shared("embedder")
    shared = source_sync.TurnResult()
    assert source_sync._fetches_stopped(run, shared)
    assert (shared.status, shared.dependency_hold) == ("dependency_hold", held.record())


def test_an_extractor_service_s_hold_stops_no_fetch_until_a_stopping_hold_replaces_it() -> None:
    """The files routed to a held service wait alone: the turn and a chat turn's later legs
    go on, until a hold that stops the turn replaces the record and stops them."""
    from types import SimpleNamespace

    from server.knowledge.app import source_sync_slack

    run: Any = SimpleNamespace(cut_by=lambda: None)
    turn = source_sync.TurnResult()
    service = dependency_holds.hold_service("http://pdf").record()
    turn.set_dependency_hold(service, stops=False)
    assert (turn.status, turn.dependency_hold, turn.complete) == ("dependency_hold", service, False)
    assert not source_sync._fetches_stopped(run, turn)
    assert not source_sync_slack._stop_now(SimpleNamespace(stopped=False, result=turn))
    upstream = dependency_holds.renew_upstream(None).record()
    turn.set_dependency_hold(upstream)
    assert (turn.dependency_hold, turn.error) == (upstream, "upstream unavailable")
    assert source_sync._fetches_stopped(run, turn)
    turn.set_dependency_hold(service, stops=False)
    assert turn.dependency_hold == upstream, "a stopping hold stays"


def test_an_extractor_service_s_hold_never_hides_the_turn_s_own_failure() -> None:
    """A file failed on its own while another waits for its held service: whichever came
    first, the turn ends `failed` with that file's error, and the service's hold is kept
    beside it, recorded and not read. A hold that stops the turn still replaces it."""
    service = dependency_holds.hold_service("http://pdf").record()
    for hold_first in (True, False):
        turn = source_sync.TurnResult()
        if hold_first:
            turn.set_dependency_hold(service, stops=False)
        turn.fail("failed", "fetch_failed:VendorError")
        if not hold_first:
            turn.set_dependency_hold(service, stops=False)
        assert (turn.status, turn.error) == ("failed", "fetch_failed:VendorError")
        assert (turn.dependency_hold, turn.complete) == (service, False)
        turn.fail("failed", "fetch_failed:NotFound")
        assert turn.error == "fetch_failed:VendorError", "the first plain failure stays"
    turn.set_dependency_hold(dependency_holds.renew_upstream(None).record())
    assert (turn.status, turn.error) == ("dependency_hold", "upstream unavailable")


def test_a_hold_set_after_a_turn_wide_status_is_stored_but_never_read(
    world: _World,
) -> None:
    """A rate limit ended the turn before its end found the upstream down: the state keeps
    the rate limit and the hold beside it, a reader is shown no hold, and the next pass
    turns the source as after a rate limit, with no wait for the hold."""
    turn = source_sync.TurnResult()
    turn.fail("rate_limited", "rate_limited")
    hold = dependency_holds.renew_upstream(None)
    turn.set_dependency_hold(hold.record())
    assert (turn.status, turn.error) == ("rate_limited", "rate_limited")
    detail: dict[str, Any] = {}
    source_sync._record_turn(detail, turn, datetime.now(UTC).isoformat(), transcribing=False)
    if (kept := source_sync._upstream_kept(turn, "")) is not None:
        detail["dependency_hold"] = kept
    assert detail["status"] == "rate_limited"
    assert detail["dependency_hold"]["dependency"] == "upstream", "stored beside the status"
    assert "dependency_hold" not in sync_of_state(detail), "shown to no reader"
    assert source_sync._stored_hold(detail) is None, "the next hold starts over"
    assert not source_sync._upstream_held(detail, datetime.now(UTC))


def test_a_written_item_charges_no_embedder_failure_and_ends_no_embedder_hold() -> None:
    """A write whose vectors were all reused asked the embedder nothing; its commit says
    the store answered."""
    held = dependency_holds.hold_shared("embedder")
    turn = source_sync.TurnResult()
    for n, reason in enumerate(
        ["write_failed:ProviderUnavailableError", "write_failed:BackendTimeoutError"]
    ):
        source_sync.wait({"id": f"f{n}", "modifiedTime": "r"}, turn, reason, "down")
    assert source_sync.counted(turn, True) == "written"
    assert dependency_holds.held_shared() == held
    assert [u.dependency for u in turn.uncharged] == ["embedder"]
    assert turn.waits == {"f1": ["r", 1, "write_failed:BackendTimeoutError"]}


def test_an_embedding_call_that_returns_ends_the_embedder_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import vector_reuse
    from server.knowledge.domain.chunking import embed_input_digest

    class _Embedder:
        model_name, dim = "fake-test", 3

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            return [[1.0, 2.0, 3.0] for _ in texts]

    async def lookup(*a: Any, **k: Any) -> dict[str, list[float]]:
        return {embed_input_digest("kept"): [0.0, 0.0, 1.0]}

    monkeypatch.setattr(vector_reuse, "_lookup", lookup)
    embedder: Any = _Embedder()

    def embed(*texts: str) -> None:
        asyncio.run(
            vector_reuse.embed_reusing(
                "acme", "ns", embedder, list(texts), source_uris=["u"], copies_of=["u"], path="sync"
            )
        )

    dependency_holds.hold_shared("embedder")
    embed("kept")
    assert dependency_holds.held_shared() is not None, "every vector reused: nothing asked"
    embed("kept", "new")
    assert dependency_holds.held_shared() is None


@pytest.mark.parametrize("package", [False, True], ids=["key", "package"])
def test_a_write_whose_embedder_this_process_cannot_build_holds_the_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch, package: bool
) -> None:
    """An embedder without its key or the local embedder's package fails every write: the
    embedder's own check meets the same refusal and counts it down, so the turn holds on
    the embedder and no file is charged. Fails with either class's `failure_dependency`
    dropped."""
    from server.embedding.embedder import EmbedderExtraMissing, EmbedderKeyMissing

    refusal = (
        EmbedderExtraMissing("local:bge-small", "fastembed is not installed")
        if package
        else EmbedderKeyMissing("m", "openai", "OPENAI_API_KEY is not set")
    )

    def builds_none() -> Any:
        raise refusal

    async def upsert(*_: Any, **__: Any) -> Any:
        return builds_none()

    monkeypatch.setattr("server.embedding.get_embedder", builds_none)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z")]
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert detail["status"] == "dependency_hold" and detail["file_waits"] == {}
    held = dependency_holds.held_shared()
    assert held is not None and held.dependency == "embedder"
    assert _uri("doc1") not in world.docs


def test_an_item_failure_is_charged_at_once_and_holds_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _down(monkeypatch, "upstream")
    world.files = [_file("bad1", DOCS, "2026-01-01T00:00:00.000Z")]
    world.file_answers["bad1"] = httpx.Response(404)
    asyncio.run(source_sync.run_sync())
    assert asked == [] and "dependency_hold" not in _detail(world)


_PDF_ROUTE = "http://extractor-pdf"  # the route the harness gives a PDF


def _downloads(world: _World, file_id: str) -> int:
    """The file's downloads: what an upload's extraction is sent after."""
    return sum(
        r.url.params.get("alt") == "media" and r.url.path.endswith(file_id) for r in world.requests
    )


def test_an_extractor_service_s_outage_holds_the_files_routed_to_it_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The PDF route's service found down holds the PDFs alone: the turn writes the other
    files, the next pass downloads no PDF while the hold runs and keeps the regular
    interval, never held or behind, and the service's answer ends the hold, so the next
    pass writes the PDF."""
    asked = _down(monkeypatch, "extractor")
    world.files = [
        _file("pdf1", PDF, "2026-01-01T00:00:00.000Z", size="14"),
        _file("doc1", DOCS, "2026-01-02T00:00:00.000Z"),
    ]
    world.extract_errors["pdf1"] = extractors.ExtractorUnavailable("no answer", url=_PDF_ROUTE)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert asked == ["extractor"] and _uri("doc1") in world.docs
    assert detail["status"] == "dependency_hold" and detail["file_waits"] == {}
    assert detail["dependency_hold"]["dependency"] == "extractor"
    assert world.states["decks"]["state_value"] == "", "the stamp holds"
    held = dependency_holds.service_held(_PDF_ROUTE)
    assert held is not None and dependency_holds.held_shared() is None

    world.files.append(_file("doc2", DOCS, "2026-01-03T00:00:00.000Z"))
    ctx = pass_context.begin(source_sync.WORKER)
    try:
        result = asyncio.run(source_sync.run_sync())
    finally:
        pass_context.clear()
    assert result.held is None and not ctx.behind and not ctx.idle
    assert _downloads(world, "pdf1") == 1 and _uri("doc2") in world.docs
    assert asked == ["extractor"], "a held service is not asked again"
    spec = registry.worker_spec(source_sync.WORKER)
    wait = supervisor.next_interval_seconds(spec, ctx, partial=bool(ctx.count))
    assert wait == spec.interval_seconds, "a pass that left held files waits the interval"

    dependency_holds.service_answered(_PDF_ROUTE)
    world.extract_errors.clear()
    asyncio.run(source_sync.run_sync())
    assert _detail(world)["status"] == "ok" and _downloads(world, "pdf1") == 2
    assert _uri("pdf1", "file") in world.docs


def test_a_sync_file_whose_call_reached_its_service_is_given_up_while_it_stays_down(
    world: _World, monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    """A file whose extraction reached the service before it went down (an upload that
    makes it exit) may be what knocked it out: each hold it meets counts one of its passes,
    so it is given up after `failures.GIVE_UP_PASSES` however long the service stays down,
    and holds the turn no more. A pass while the hold runs downloads it not and counts
    nothing."""
    _down(monkeypatch, "extractor")
    world.files = [_file("pdf1", PDF, "2026-01-01T00:00:00.000Z", size="14")]
    world.extract_errors["pdf1"] = extractors.ExtractorUnavailable(
        "the extractor is unreachable: RemoteProtocolError", url=_PDF_ROUTE, sent=True
    )
    for n in range(1, failures.GIVE_UP_PASSES + 1):
        asyncio.run(source_sync.run_sync())
        assert _detail(world)["file_waits"]["pdf1"][1:] == [n, "extractor_unavailable"]
        asyncio.run(source_sync.run_sync())  # the hold runs: no download, nothing counted
        assert _downloads(world, "pdf1") == n
        clock.t += failures.HOLD_MAX_S + 1  # the hold ended; the service is still down
    detail = _detail(world)
    assert detail["status"] == "ok", "given up, it holds the turn no more"
    assert _counts(detail) == {"item": 0, "dependency": 1, "queued": 0}


def test_a_sync_turn_holds_again_while_its_extractor_s_capabilities_cannot_be_read(
    world: _World, monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    """A service still down after its hold ends holds the files routed to it again when
    the next pass cannot read its capabilities: the check confirms it, the hold renews
    (with a doubled backoff just after the last one ended, from the first a sync interval
    later), each turn ends `dependency_hold` and not `failed`, and no file of the route
    is downloaded until the service answers."""
    asked = _down(monkeypatch, "extractor")
    world.files = [_file("pdf1", PDF, "2026-01-01T00:00:00.000Z", size="14")]
    world.extract_errors["pdf1"] = extractors.ExtractorUnavailable("no answer", url=_PDF_ROUTE)
    asyncio.run(source_sync.run_sync())
    first = dependency_holds.service_held(_PDF_ROUTE)
    assert first is not None and first.backoff_s == failures.HOLD_FIRST_S
    world.extractor_down = True
    clock.t += failures.HOLD_FIRST_S + 1  # the hold ended; the service is still down
    for _ in range(2):  # past the hold, then while the renewed one runs
        asyncio.run(source_sync.run_sync())
        detail = _detail(world)
        assert detail["status"] == "dependency_hold", detail.get("error")
        assert detail["dependency_hold"]["dependency"] == "extractor"
        assert detail["file_waits"] == {}
    renewed = dependency_holds.service_held(_PDF_ROUTE)
    assert renewed is not None and renewed.backoff_s == 2 * failures.HOLD_FIRST_S
    assert asked == ["extractor", "extractor"], "the renewed hold is asked of no check"
    assert world.capability_calls == 2 and _downloads(world, "pdf1") == 1
    clock.t += registry.worker_spec(source_sync.WORKER).interval_seconds
    asyncio.run(source_sync.run_sync())
    assert _detail(world)["status"] == "dependency_hold"
    later = dependency_holds.service_held(_PDF_ROUTE)
    assert later is not None and later.backoff_s == failures.HOLD_FIRST_S
    assert _downloads(world, "pdf1") == 1

    world.extractor_down = False
    world.extract_errors.clear()
    clock.t += failures.HOLD_MAX_S + 1
    asyncio.run(source_sync.run_sync())
    assert _detail(world)["status"] == "ok" and _uri("pdf1", "file") in world.docs


@pytest.mark.parametrize("back", [True, False], ids=["answered", "still_down"])
def test_a_hold_that_ends_partway_through_a_pass_reads_the_capabilities_again(
    world: _World, monkeypatch: pytest.MonkeyPatch, clock: _Clock, back: bool
) -> None:
    """The PDF route's capabilities cannot be read and its check confirms it down, so the
    first PDF waits, and the second waits out the hold with no read of its own; the hold
    then ends before the pass reaches the third PDF, its service answering another caller
    or its hold running out. That PDF reads the capabilities again, never the first
    read's failure: written once the service answers, held again while it stays down.
    Either way the turn ends `dependency_hold`, never `failed`."""
    asked = _down(monkeypatch, "extractor")
    world.extractor_down = True
    # Newest first: handled in the listed order.
    world.files = [
        _file("pdf1", PDF, "2026-01-04T00:00:00.000Z", size="14"),
        _file("pdf1b", PDF, "2026-01-03T00:00:00.000Z", size="14"),
        _file("doc1", DOCS, "2026-01-02T00:00:00.000Z"),
        _file("pdf2", PDF, "2026-01-01T00:00:00.000Z", size="14"),
    ]
    written = writes.handle_knowledge_upsert

    async def upsert(inp: Any, *a: Any, **kw: Any) -> Any:
        out = await written(inp, *a, **kw)
        if inp.source_uri == _uri("doc1"):  # after pdf1b, before pdf2
            if back:
                world.extractor_down = False
                dependency_holds.service_answered(_PDF_ROUTE)  # another caller's read
            else:
                clock.t += failures.HOLD_FIRST_S + 1  # the hold ran out
        return out

    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert detail["status"] == "dependency_hold", detail.get("error")
    assert _downloads(world, "pdf1") == _downloads(world, "pdf1b") == 0
    assert world.capability_calls == 2, "pdf1's read and pdf2's: none for pdf1b"
    assert (_uri("pdf2", "file") in world.docs) is back
    assert asked == ["extractor"] * (1 if back else 2)
    held = dependency_holds.service_held(_PDF_ROUTE)
    assert (held is None) is back


def test_an_extractor_whose_capabilities_cannot_be_read_but_answers_its_check_fails_the_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A service whose capabilities read fails but which answers its check is no outage:
    the turn ends `failed`, nothing is held, and the format's other files ask no second
    check in the pass."""
    asked = _down(monkeypatch)
    world.extractor_down = True
    world.files = [
        _file("pdf1", PDF, "2026-01-01T00:00:00.000Z", size="14"),
        _file("pdf2", PDF, "2026-01-02T00:00:00.000Z", size="14"),
    ]
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert detail["status"] == "failed"
    assert detail["error"] == "extractor_unavailable: pdf: the extractor is unreachable"
    assert asked == ["extractor"] and dependency_holds.service_held(_PDF_ROUTE) is None
    assert _downloads(world, "pdf1") == _downloads(world, "pdf2") == 0


def test_an_extractor_failure_is_checked_at_the_service_it_came_from(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[set[str]] = []

    async def services_down(urls: Any) -> frozenset[str]:
        asked.append(set(urls))
        return frozenset()

    monkeypatch.setattr(dependency_checks, "services_down", services_down)
    world.files = [_file("pdf1", PDF, "2026-01-01T00:00:00.000Z")]
    world.extract_errors["pdf1"] = extractors.ExtractorUnavailable("no answer", url=_PDF_ROUTE)
    asyncio.run(source_sync.run_sync())
    assert asked == [{_PDF_ROUTE}]
    assert _detail(world)["file_waits"]["pdf1"][1:] == [1, "extractor_unavailable"]


@pytest.mark.parametrize(
    "refusal",
    [
        extractors.ExtractorRefused("the extractor answered 401", url="http://pdf"),
        extractors.FormatUnavailable("the extractor for pdf does not declare it"),
    ],
    ids=["credential", "format"],
)
def test_an_extractor_s_configuration_is_charged_to_the_item_with_no_check(
    world: _World, monkeypatch: pytest.MonkeyPatch, refusal: Exception
) -> None:
    """A refused credential or a format no extractor takes is the deployment's
    configuration, not an outage: each pass charges the file, class `item`, and no check
    is spent on it."""
    asked = _down(monkeypatch, "extractor")
    world.files = [_file("pdf1", PDF, "2026-01-01T00:00:00.000Z")]
    world.extract_errors["pdf1"] = refusal
    for _ in range(failures.GIVE_UP_PASSES):
        asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert asked == [] and "dependency_hold" not in detail
    reason = f"fetch_failed:{type(refusal).__name__}"
    assert detail["file_waits"]["pdf1"][1:] == [failures.GIVE_UP_PASSES, reason]
    assert _counts(detail) == {"item": 1, "dependency": 0, "queued": 0}


@pytest.mark.parametrize("entry", [["r", "3", "http_503"], ["r", None, "http_503"], ["r", 3]])
def test_an_entry_with_no_int_passes_is_no_wait_to_the_counts_and_the_turn(
    entry: list[Any],
) -> None:
    """The health page's counts and the turn's charging read an entry's passes one way
    (`failures.wait_passes`): one they cannot read is dropped, never counted or raised on."""
    turn = source_sync.TurnResult()
    turn.waits = {"f1": entry}
    assert failures.failed_counts(turn.waits) == {"item": 0, "dependency": 0, "queued": 0}
    assert not failures.given_up(entry)
    assert source_sync._waiting(turn, {"id": "f1", "modifiedTime": "r"}) is None
    assert turn.waits == {}


def test_a_hold_a_mirrored_turn_set_starts_no_other_mirrored_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started: list[str] = []

    async def one(src: Any, run: Any, result: Any, **_: Any) -> None:
        started.append(src.name)
        dependency_holds.hold_shared("embedder")

    monkeypatch.setattr(source_sync, "_sync_one", one)
    monkeypatch.setattr(source_sync, "worker_copied", lambda src: False)
    run = source_sync.Pass(budget=source_sync._budget(), left=10)
    starts = functools.partial(
        source_sync._start_mirrored,
        [_source("a"), _source("b")],
        run,
        source_sync.PassResult(),
    )
    asyncio.run(InFlight(2).run(starts))
    assert started == ["a"]


def test_held_pass_marks_behind_not_idle(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A store outage the first namespace source's turn confirmed: the second starts no
    turn, the next pass resumes at it, and the pass is held and behind, never idle."""
    first, second = _source("aaa"), _source("bbb")
    world.sources = [first, second]
    turned: list[str] = []

    async def turn(src: KnowledgeSource, *a: Any) -> source_sync.TurnResult:
        turned.append(src.name)
        dependency_holds.hold_shared("store")
        return source_sync.TurnResult()

    monkeypatch.setattr(source_sync, "_turn", turn)
    ctx = pass_context.begin(source_sync.WORKER)
    try:
        result = asyncio.run(source_sync.run_sync())
    finally:
        pass_context.clear()
    held = dependency_holds.held_shared()
    assert turned == ["aaa"] and held is not None
    assert ctx.cursor == source_sync._cursor_of(second)
    assert result.held == {"dependency": "store", "until": held.until.isoformat()}
    assert ctx.behind and not ctx.idle


def test_a_shared_dependency_down_at_a_turn_s_end_leaves_the_upstream_unasked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pass stops on a shared hold, so the upstream is not probed as well: its failure
    stays uncharged like the store's, and the turn records the store's hold."""
    asked = _down(monkeypatch, "store", "upstream")
    turn = source_sync.TurnResult()
    for n, reason in enumerate(["http_503", "write_failed:BackendTimeoutError"]):
        source_sync.wait({"id": f"f{n}", "modifiedTime": "r"}, turn, reason, "down")
    asyncio.run(source_sync.resolve_uncharged(_source(), turn))
    assert asked == ["store"]
    assert turn.dependency_hold is not None and turn.dependency_hold["dependency"] == "store"
    assert turn.status == "dependency_hold" and turn.waits == {} and turn.uncharged == []


# ---- a 10-minute embedder outage: every item written within 15 minutes of recovery ----

_OUTAGE_S = 600.0  # the embedder answers nothing for 10 minutes
_RECOVERY_S = 900.0  # every item is written within 15 minutes of its recovery


def test_sync_pass_cadence_after_hold(
    world: _World, monkeypatch: pytest.MonkeyPatch, clock: _Clock
) -> None:
    """Passes run as the supervisor runs them, each `supervisor.next_interval_seconds`
    after the last, while the PDF route's extractor answers nothing for over two sync
    intervals. A service's hold is one tenant's route, so every pass of the outage keeps
    the regular interval, never the held one, and asks the service again with the file
    it fetches first, and no item spends a pass; a hold ends within the interval, so once
    the service answers, the next pass sends the PDFs again and writes every item within
    15 minutes."""
    spec = registry.worker_spec(source_sync.WORKER)
    interval = float(spec.interval_seconds)
    outage = 2.2 * interval
    assert failures.HOLD_MAX_S < interval <= _RECOVERY_S

    async def services_down(urls: Any) -> frozenset[str]:
        return frozenset(urls) if clock.t < outage else frozenset()

    monkeypatch.setattr(dependency_checks, "services_down", services_down)
    ids = [f"pdf{i:02d}" for i in range(20)]
    world.files = [_file(i, PDF, "2026-01-01T00:00:00.000Z") for i in ids]
    turned: list[float] = []
    while len(world.docs) < len(ids):
        assert clock.t <= outage + interval, f"{len(world.docs)} written"
        down_now = clock.t < outage
        world.extract_errors = {
            i: extractors.ExtractorUnavailable("no answer", url=_PDF_ROUTE) for i in ids if down_now
        }
        sent = sum(_downloads(world, i) for i in ids)
        ctx = pass_context.begin(spec.name)
        try:
            asyncio.run(source_sync.run_sync())
        finally:
            pass_context.clear()
        if sum(_downloads(world, i) for i in ids) > sent:
            turned.append(clock.t)
        wait = supervisor.next_interval_seconds(spec, ctx, partial=bool(ctx.count))
        if down_now:
            assert _detail(world)["file_waits"] == {}, "no item spent a pass"
            assert not ctx.behind and wait == interval, "the pass keeps the interval"
        clock.t += wait
    first_after = min(t for t in turned if t >= outage)
    assert first_after - outage <= interval
    assert len([t for t in turned if t < outage]) == 3, "each pass of the outage asked again"


class _DownUntil:
    """An embedder that answers nothing until `clock` reaches `up_at`."""

    model_name, dim = "fake-test", 3

    def __init__(self, clock: Any, up_at: float) -> None:
        self.clock, self.up_at = clock, up_at

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        if self.clock.t < self.up_at:
            raise memory_unavailable()
        return [[1.0, 2.0, 3.0] for _ in texts]


@pytest.mark.asyncio
async def test_memory_rows_not_charged(
    stub_store: tuple[dict[str, Any], Any, Any],
) -> None:
    """The memory embedding worker keeps its own outage handling (`Outage`), apart from
    the knowledge holds: through a 10-minute outage, each pass the supervisor's interval
    after the last, no row spends an attempt, and every row is embedded within 15 minutes
    of recovery."""
    env, mclock, one_pass = stub_store
    env["stubs"][:] = memory_stubs("a", "b", "c")
    up_at = mclock.t + _OUTAGE_S
    env["embedder"] = _DownUntil(mclock, up_at)
    spec = registry.worker_spec("embedding_worker")
    while env["stubs"]:
        assert mclock.t <= up_at + _RECOVERY_S
        ctx = pass_context.begin(spec.name)
        try:
            await one_pass()
        finally:
            pass_context.clear()
        assert all(
            (s["embed_attempts"], s.get("embed_failed_at")) == (0, None) for s in env["stubs"]
        )
        mclock.advance(supervisor.next_interval_seconds(spec, ctx, partial=bool(ctx.count)))
    assert mclock.t > up_at


def test_code_rows_not_charged() -> None:
    """The same for code embedding recovery: through a 10-minute outage no stub is
    rewritten (no attempt, no failed stamp), and every stub is embedded within 15
    minutes of recovery."""
    from server.code.workers import embed_recovery
    from tests.unit.test_code_embed_recovery_outage import _Down as _CodeDown
    from tests.unit.test_code_embed_recovery_outage import _embed
    from tests.unit.test_code_embed_recovery_outage import _stub as code_stub

    stubs = [code_stub("acme", i) for i in range(4)]
    embedder = _CodeDown()
    spec = registry.worker_spec("code_embed_recovery")
    t = 0.0
    while stubs:
        assert t <= _OUTAGE_S + _RECOVERY_S
        embedder.down = t < _OUTAGE_S
        ctx = pass_context.begin(spec.name)
        try:
            repo = asyncio.run(
                _embed([dict(s) for s in stubs], embedder, embed_recovery.CodeEmbedRecoveryResult())
            )
        finally:
            pass_context.clear()
        assert all(r["embedding_dim"] == embedder.dim for r in repo.written), "only vectors"
        written = {r["context_text"] for r in repo.written}
        stubs = [s for s in stubs if s["context_text"] not in written]
        t += supervisor.next_interval_seconds(spec, ctx, partial=bool(ctx.count))
    assert t > _OUTAGE_S


def test_a_clean_turn_after_a_hold_retries_the_items_given_up_on_a_dependency(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """bad1 is given up on a 5xx its upstream answered; bad2 then meets an outage. Once
    the upstream answers again, a clean turn records a retry request for the dependency
    class, and the next turn lists in full and gives bad1 one more try."""
    _down(monkeypatch)
    world.files = [_file("bad1", DOCS, "2026-01-01T00:00:00.000Z")]
    world.file_answers["bad1"] = httpx.Response(503)
    for _ in range(failures.GIVE_UP_PASSES):
        asyncio.run(source_sync.run_sync())
    assert _counts(_detail(world))["dependency"] == 1

    _down(monkeypatch, "upstream")
    world.files.append(_file("bad2", DOCS, "2026-01-02T00:00:00.000Z"))
    world.file_answers["bad2"] = httpx.Response(503)
    asyncio.run(source_sync.run_sync())
    assert _detail(world)["status"] == "dependency_hold"

    _down(monkeypatch)
    world.file_answers.clear()
    _expire_hold(world)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert detail["status"] == "ok" and "dependency_hold" not in detail
    assert (detail["full"], detail["retry_classes"]) == (True, ["dependency"])
    assert detail["requested_at"]
    assert _fetched(world, "bad1") == failures.GIVE_UP_PASSES

    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert _fetched(world, "bad1") == failures.GIVE_UP_PASSES + 1
    assert not {"requested_at", "retry_classes", "retry_for"} & set(detail)
    assert _counts(detail) == {"item": 0, "dependency": 0, "queued": 0}


@pytest.mark.parametrize(
    ("recovered", "fails", "asks"),
    [("extractor", False, True), ("extractor", True, False), ("embedder", False, False)],
    ids=["clean", "failing", "another-dependency"],
)
def test_a_process_recovery_retries_the_failures_it_caused_after_a_clean_turn_only(
    world: _World, monkeypatch: pytest.MonkeyPatch, recovered: str, fails: bool, asks: bool
) -> None:
    """A process's hold, a shared one or an extractor service's, that ended since the
    source's last turn counts as a recovery of the items given up because that dependency
    failed: a failing turn's stamp must not read as a request, and another dependency's
    recovery buys them no further fetch."""
    _down(monkeypatch)
    world.files = [_file("pdf1", PDF, "2026-01-01T00:00:00.000Z")]
    world.extract_errors["pdf1"] = extractors.ExtractorUnavailable("no answer")
    for _ in range(failures.GIVE_UP_PASSES):
        asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert _counts(detail)["dependency"] == 1 and "requested_at" not in detail
    if recovered == "extractor":
        dependency_holds.hold_service(_PDF_ROUTE)
        dependency_holds.service_answered(_PDF_ROUTE)
    else:
        dependency_holds.hold_shared(recovered)  # type: ignore[arg-type]
        dependency_holds.answered(recovered)  # type: ignore[arg-type]
    if fails:
        world.files.append(_file("bad2", DOCS, "2026-01-02T00:00:00.000Z"))
        world.file_answers["bad2"] = httpx.Response(401)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert detail["status"] == ("credential_invalid" if fails else "ok")
    assert ("requested_at" in detail) is asks
    if asks:
        assert detail["retry_classes"] == ["dependency"]


def test_one_extractor_service_s_answer_is_no_recovery_while_another_is_held(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file given up on an extractor names no service, so another service's answer
    while the PDF route's hold runs records no recovery, and the clean turn asks for no
    retry that would only send the PDF to wait for its route; the PDF route's answer, the
    last held service's, records it, and the next clean turn asks."""
    _down(monkeypatch)
    world.files = [_file("pdf1", PDF, "2026-01-01T00:00:00.000Z")]
    world.extract_errors["pdf1"] = extractors.ExtractorUnavailable("no answer")
    for _ in range(failures.GIVE_UP_PASSES):
        asyncio.run(source_sync.run_sync())
    assert _counts(_detail(world))["dependency"] == 1
    other = "http://extractor-media"
    dependency_holds.hold_service(_PDF_ROUTE)
    dependency_holds.hold_service(other)
    dependency_holds.service_answered(other)
    assert dependency_holds.recovered_since(None) == frozenset()
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert detail["status"] == "ok" and "requested_at" not in detail

    dependency_holds.service_answered(_PDF_ROUTE)
    assert dependency_holds.recovered_since(None) == {"extractor"}
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert "requested_at" in detail and detail["retry_classes"] == ["dependency"]


def test_a_recovery_a_failing_turn_met_is_retried_after_the_next_clean_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first turn after an upstream hold charges a 5xx the upstream now answers and
    ends failed, which records no request; the clean turn after it records the request
    for the items given up while the upstream did not answer."""
    _down(monkeypatch)
    world.files = [_file("bad1", DOCS, "2026-01-01T00:00:00.000Z")]
    world.file_answers["bad1"] = httpx.Response(503)
    for _ in range(failures.GIVE_UP_PASSES):
        asyncio.run(source_sync.run_sync())
    _down(monkeypatch, "upstream")
    world.files.append(_file("bad2", DOCS, "2026-01-02T00:00:00.000Z"))
    world.file_answers["bad2"] = httpx.Response(503)
    asyncio.run(source_sync.run_sync())
    assert _detail(world)["status"] == "dependency_hold"

    _down(monkeypatch)
    _expire_hold(world)
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert detail["status"] == "failed" and "requested_at" not in detail
    assert detail["dependencies_recovered"] == ["upstream"]

    world.file_answers.clear()
    asyncio.run(source_sync.run_sync())
    detail = _detail(world)
    assert detail["status"] == "ok" and "dependencies_recovered" not in detail
    assert (detail["full"], detail["retry_classes"]) == (True, ["dependency"])


def test_an_extractor_check_that_gets_no_answer_counts_it_down_within_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A service that never answers its capabilities is down once the check's own bound
    passes, not the extraction timeout later."""

    async def never(url: str) -> Any:
        await asyncio.sleep(3600)

    monkeypatch.setattr(extractors, "capabilities", never)
    monkeypatch.setattr(dependency_checks, "_SERVICE_CHECK_S", 0.05, raising=False)
    started = time.monotonic()
    down = asyncio.run(asyncio.wait_for(dependency_checks.services_down({"http://slow"}), 5))
    assert down == {"http://slow"} and time.monotonic() - started < 1


def test_a_held_pass_reads_no_source_after_its_retirements(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared hold is read in memory right after the retirements, so a pass held for the
    whole outage reads no source list, cell refusal, registry or sync state."""

    async def unread(*a: Any, **k: Any) -> Any:
        raise AssertionError("a held pass reads nothing past its retirements")

    monkeypatch.setattr(source_sync.store, "all_active_sources", unread)
    monkeypatch.setattr(source_sync.store, "read_states", unread)
    monkeypatch.setattr(source_sync.org_registry, "work_refused", unread)
    dependency_holds.hold_shared("store")
    result = asyncio.run(source_sync.run_sync())
    assert result.held is not None and result.held["dependency"] == "store"


# ---- the ingest worker ------------------------------------------------------------


def test_an_ingest_pass_takes_no_job_while_a_shared_dependency_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def due(*a: Any, **k: Any) -> Any:
        raise AssertionError("a held pass reads no queue")

    monkeypatch.setattr(ingest_jobs, "due", due)
    dependency_holds.hold_shared("store")
    ctx = pass_context.begin("knowledge_ingest")
    try:
        result = asyncio.run(ingest_worker.run_pass())
    finally:
        pass_context.clear()
    assert result.state is None and ctx.idle


def _queued(namespace: str, filename: str) -> dict[str, Any]:
    """A pending job as the queue offers it, its route format read from its name as
    `ingest_jobs.submit` stores it."""
    job = {
        "org": "o",
        "namespace": namespace,
        "ingestion_id": f"{namespace}/{filename}",
        "filename": filename,
        "content_type": "",
        "options": "{}",
        "format": "",
        "transcript_sha256": "",
    }
    return {**job, "route_format": job_routes.route_format(job)}


class _Queue:
    """The ingest queue by namespace, read as `ingestions.due` reads it: each namespace's
    first job its held routes leave in, in the order the statement sorts them. Every job
    is its own source. `take_and_run` runs a PDF to `ready`; a Word job asks the service
    at `word`, which is down, so its run holds the service again and goes back to
    pending. A job read or written outside a run (`get_ingestion`, `insert_ingestion`) is
    read pending and written whole, under a lease nobody else holds."""

    def __init__(self, jobs: dict[str, list[dict[str, Any]]], word: str) -> None:
        self.jobs, self.word = jobs, word
        self.reads: list[int] = []
        self.taken: list[str] = []
        self.read: dict[str, dict[str, Any]] = {}
        self.written: list[dict[str, Any]] = []

    def _job(self, namespace: str, ingestion_id: str) -> dict[str, Any]:
        return next(j for j in self.jobs[namespace] if j["ingestion_id"] == ingestion_id)

    async def get_ingestion(self, org: str, namespace: str, ingestion_id: str) -> Any:
        job = self._job(namespace, ingestion_id)
        stored = {"source_uri": job["ingestion_id"], "upload_id": "u", "sha256": "a" * 64}
        row = ingestions.ingestion_row({**job, **stored, "state": "pending"})
        self.read[ingestion_id] = row
        return dict(row)

    async def insert_ingestion(self, row: dict[str, Any]) -> None:
        self.written.append(row)
        self._job(row["namespace"], row["ingestion_id"])["route_format"] = row["route_format"]

    async def due(self, limit: int, *, held: Any, **_: Any) -> list[dict[str, Any]]:
        self.reads.append(limit)
        firsts = [
            next(
                (j for j in jobs if not held_out(held, j["route_format"], j["content_type"])), None
            )
            for jobs in self.jobs.values()
        ]
        return [j for j in firsts if j is not None][:limit]

    async def take_and_run(self, job: dict[str, Any]) -> str:
        self.taken.append(job["ingestion_id"])
        if job["route_format"] == "docx":
            dependency_holds.hold_service(self.word)
            return "pending"
        self.jobs[job["namespace"]].remove(job)
        return "ready"


@pytest.fixture
def word_queue(monkeypatch: pytest.MonkeyPatch, settings_override: Any) -> Any:
    """Install a `_Queue` over the jobs given, Word files routed to the default service
    and PDFs to another."""
    from server.core import org_registry
    from server.knowledge.app import ingest_run

    settings_override(
        document_extractor_url="http://word:9000",
        document_extractors_json='{"pdf": "http://pdf"}',
    )

    async def refused() -> frozenset[str]:
        return frozenset()

    def install(jobs: dict[str, list[dict[str, Any]]]) -> _Queue:
        queue = _Queue(jobs, "http://word:9000")
        monkeypatch.setattr(ingestions, "due", queue.due)
        monkeypatch.setattr(ingestions, "get_ingestion", queue.get_ingestion)
        monkeypatch.setattr(ingestions, "insert_ingestion", queue.insert_ingestion)
        monkeypatch.setattr(leases, "take", _free_lease)
        monkeypatch.setattr(ingest_run, "take_and_run", queue.take_and_run)
        monkeypatch.setattr(org_registry, "work_refused", refused)
        return queue

    return install


async def _free_lease(name: str, **_: Any) -> Any:
    """A lease nobody else holds."""

    async def release() -> None:
        return None

    return SimpleNamespace(name=name, release=release)


def _ingest_pass() -> dict[str, Any]:
    ctx = pass_context.begin("knowledge_ingest")
    try:
        asyncio.run(ingest_worker.run_pass())
    finally:
        pass_context.clear()
    return ctx.outcome


def test_jobs_waiting_for_a_held_route_take_no_lease_and_no_turn_of_another_namespace(
    word_queue: Any,
) -> None:
    """Forty namespaces hold several Word files each, routed to the held service, and come
    ahead of another's PDF, routed to another. The pass's one queue read leaves the Word
    files out, so the PDF runs at once, and no Word job is leased or read. Once the
    service answered, the queue offers the Word jobs again in their order, and the first
    one runs."""
    jobs = {f"ns{n}": [_queued(f"ns{n}", f"f{i}.docx") for i in range(4)] for n in range(40)}
    queue = word_queue({**jobs, "late": [_queued("late", "deck.pdf")]})
    dependency_holds.hold_service("http://word:9000")

    assert _ingest_pass() == {"ran": 1, "state": "ready", "passed_over": 0, "held_route": ""}
    assert (queue.taken, queue.reads) == (["late/deck.pdf"], [8])

    dependency_holds.service_answered("http://word:9000")
    _ingest_pass()
    assert (queue.taken[-1], queue.reads[-1]) == ("ns0/f0.docx", 8)


def test_jobs_an_earlier_build_queued_on_a_held_route_keep_no_namespace_waiting(
    word_queue: Any,
) -> None:
    """Nine namespaces each come first with a Word file an earlier build queued with no
    route format, routed to the held service, ahead of another's PDF. The queue read
    cannot leave them out, so the first pass passes over the eight it read and writes
    their route format, nothing else of them changed; the next read leaves those out, and
    the PDF runs at the next pass. No Word job is run."""
    older = {f"ns{n}": [{**_queued(f"ns{n}", "f.docx"), "route_format": ""}] for n in range(9)}
    queue = word_queue({**older, "late": [_queued("late", "deck.pdf")]})
    dependency_holds.hold_service("http://word:9000")

    passed = {"passed_over": 8, "held_route": "word:9000"}
    assert _ingest_pass() == {"ran": 0, "state": "", **passed}
    assert [r["namespace"] for r in queue.written] == [f"ns{n}" for n in range(8)]
    assert _ingest_pass() == {
        "ran": 1,
        "state": "ready",
        "passed_over": 1,
        "held_route": "word:9000",
    }
    assert queue.taken == ["late/deck.pdf"]
    assert {j["route_format"] for n in range(9) for j in queue.jobs[f"ns{n}"]} == {"docx"}
    for row in queue.written:  # its route format alone changed, as a new version
        read = queue.read[row["ingestion_id"]]
        assert row["version"] > read["version"]
        assert {**row, "version": 0} == {**read, "route_format": "docx", "version": 0}
    assert _ingest_pass()["passed_over"] == 0, "the read leaves them all out"
    assert len(queue.written) == 9


def test_a_deleted_org_s_job_on_a_held_route_is_neither_passed_over_nor_written(
    word_queue: Any,
) -> None:
    """A deleted org left an open Word file an earlier build queued with no route format,
    on the held service, beside an active org's. The queue read leaves out only the
    refused orgs, never a deleted one, so it offers both. The pass writes the route format
    of the active org's job alone: the deleted org's job gets nothing from it, no new
    version that would outlive the org's delete, and no count among the passed over."""
    from server.core import org_registry

    gone = {**_queued("gone", "f.docx"), "org": "gone", "route_format": ""}
    queue = word_queue(
        {"gone": [gone], "live": [{**_queued("live", "f.docx"), "route_format": ""}]}
    )
    org_registry._local._reset_for_tests({"gone": "deleted"}, read_age_s=0.0, due_in_s=math.inf)
    dependency_holds.hold_service("http://word:9000")

    outcome = _ingest_pass()
    assert [r["namespace"] for r in queue.written] == ["live"]
    assert queue.taken == [] and gone["route_format"] == ""
    assert outcome == {"ran": 0, "state": "", "passed_over": 1, "held_route": "word:9000"}


def test_a_deleted_org_s_job_takes_no_probe_of_a_route_whose_hold_ran_out(
    word_queue: Any, clock: _Clock
) -> None:
    """The Word service's hold ran out with no answer since, and the queue offers a deleted
    org's Word job ahead of an active org's. The active org's job asks the service whether
    it is back: the deleted org's takes no probe the pass would then skip."""
    from server.core import org_registry

    gone = {**_queued("gone", "f.docx"), "org": "gone"}
    queue = word_queue({"gone": [gone], "live": [_queued("live", "f.docx")]})
    org_registry._local._reset_for_tests({"gone": "deleted"}, read_age_s=0.0, due_in_s=math.inf)
    dependency_holds.hold_service("http://word:9000")
    held = dependency_holds.service_held("http://word:9000")
    assert held is not None
    clock.t = (held.until - _EPOCH).total_seconds()

    assert _ingest_pass()["ran"] == 1
    assert queue.taken == ["live/f.docx"]


def test_a_cell_writes_no_route_format_for_an_org_without_a_live_row(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    """On a cell whose registry is required, the Postgres queue read leaves out the refused
    orgs and the deleted ones, not an org with no row at all, which `takes_work` refuses.
    Its open Word job on the held service, queued with no route format, is not filled;
    the active org's beside it is."""
    from server.core import cell, org_registry, pg
    from server.knowledge.app import ingest_run
    from server.knowledge.store import pg_jobs

    settings_override(
        cell="eu-1",
        document_extractor_url="http://word:9000",
        document_extractors_json='{"pdf": "http://pdf"}',
    )
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(org_registry, "_holds", True)
    monkeypatch.setattr(org_registry, "_loaded", True)
    monkeypatch.setattr(org_registry, "_required", True)
    monkeypatch.setattr(org_registry, "_orgs", {"o": "active"})
    monkeypatch.setattr(cell, "gate_reason", lambda: "")
    monkeypatch.setattr(ingest_jobs, "_last_org", {})
    jobs = [
        {**_queued("gone", "f.docx"), "org": "gone", "route_format": ""},
        {**_queued("live", "f.docx"), "route_format": ""},
    ]
    filled: list[tuple[str, ...]] = []

    async def due(limit: int, **_: Any) -> list[dict[str, Any]]:
        return jobs[:limit]

    async def fill(*key_and_format: str) -> None:
        filled.append(key_and_format)

    monkeypatch.setattr(pg_jobs, "due", due)
    monkeypatch.setattr(pg_jobs, "fill_route_format", fill)
    dependency_holds.hold_service("http://word:9000")

    offer = asyncio.run(
        ingest_jobs.offered(
            8,
            stale_after_s=60,
            refused=[],
            lane=ingestions.Lane.INGEST,
            route_of=ingest_run.route_of,
            probing=set(),
        )
    )

    assert filled == [("o", "live", "live/f.docx", "docx")]
    assert offer.jobs == [] and offer.passed == {"http://word:9000": 1}


def test_a_namespace_s_pdf_behind_its_held_word_files_runs_while_the_hold_renews(
    word_queue: Any, clock: _Clock
) -> None:
    """One namespace queues a hundred Word files, then a PDF; another, three Word files.
    The Word files' service is down. The first pass runs the PDF. Each hold end lets one
    Word job ask the service, whose failed call holds it again for twice as long: the
    other namespace's first Word job, offered by the same read, is passed over; and every
    pass while the hold runs reads the queue once and finds nothing to run."""
    one = [_queued("one", f"f{i}.docx") for i in range(100)] + [_queued("one", "deck.pdf")]
    queue = word_queue({"one": one, "two": [_queued("two", f"g{i}.docx") for i in range(3)]})
    dependency_holds.hold_service("http://word:9000")

    assert _ingest_pass()["state"] == "ready" and queue.taken == ["one/deck.pdf"]
    probes: list[tuple[float, dict[str, Any]]] = []
    for _ in range(4):
        held = dependency_holds.service_held("http://word:9000")
        assert held is not None
        for _ in range(3):  # idle passes while the hold runs
            clock.t += 5
            assert _ingest_pass()["ran"] == 0
        clock.t = (held.until - _EPOCH).total_seconds()
        probes.append((held.backoff_s, _ingest_pass()))
    assert queue.taken[1:] == ["one/f0.docx"] * 4
    assert [b for b, _ in probes] == [30, 60, 120, 240]
    probe = {"ran": 1, "state": "pending", "passed_over": 1, "held_route": "word:9000"}
    assert [o for _, o in probes] == [probe] * 4
    assert len(queue.reads) == 1 + 4 * 4, "each pass reads the queue once"


@pytest.mark.parametrize("held", ["route", "unread"])
def test_an_org_s_embedding_route_hold_leaves_its_job_pending_uncharged(
    held: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ingest job whose embedding call its org's route held, or that met the routes
    unread, goes back to pending until the route's wait ends, its attempt given back.
    Nothing holds the process's shared embedder, which every org's jobs read."""
    from server.core.datetimes import utc_now
    from server.core.errors import EmbeddingRouteHeld
    from server.knowledge.app import ingest_run
    from server.llm import customer
    from server.settings import settings

    saved: list[dict[str, Any]] = []

    async def save(job: dict[str, Any], **fields: Any) -> dict[str, Any]:
        saved.append(fields)
        return {**job, **fields}

    async def retired(job: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(ingest_run, "_save", save)
    monkeypatch.setattr(ingest_run, "_retire_unpublished", retired)
    if held == "route":
        failed: Exception = EmbeddingRouteHeld("the org's embedding route is held", hold_s=45)
        wait_s = 45.0
    else:
        failed = customer.SwitchUnread("the org embedding routes could not be read")
        wait_s = settings.model_calls_policy_refresh_seconds
    job = {"ingestion_id": "j1", "format": "markdown", "transcript_sha256": "", "attempts": 2}
    before = utc_now()
    assert asyncio.run(ingest_run._after_failure(job, failed)) == "pending"
    fields = saved[-1]
    assert (fields["state"], fields["error_code"], fields["attempts"]) == (
        "pending",
        "dependency_hold",
        1,
    )
    waited = (fields["next_attempt_at"].replace(tzinfo=UTC) - before).total_seconds()
    assert wait_s - 1 <= waited <= wait_s + 5
    assert dependency_holds.held_shared() is None


def test_an_extractor_service_s_outage_holds_the_jobs_routed_to_it_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transcription whose transcriber does not answer its check holds that job, by the
    service's hold, and never the process: the ingest worker reads its queue, and a sync
    turn that calls no extractor fetches and writes. The service's answer ends its hold."""
    from server.core import org_registry
    from server.knowledge.app import ingest_run

    url = "http://stt"

    async def answers(services: Any, **_: Any) -> dict[str, bool]:
        return {u: False for u in services}

    saved: list[dict[str, Any]] = []

    async def save(job: dict[str, Any], **fields: Any) -> dict[str, Any]:
        saved.append(fields)
        return {**job, **fields}

    async def retired(job: dict[str, Any]) -> None:
        return None

    monkeypatch.setattr(extractors, "answers", answers)
    monkeypatch.setattr(ingest_run, "_save", save)
    monkeypatch.setattr(ingest_run, "_retire_unpublished", retired)
    job = {"ingestion_id": "j1", "format": "audio", "transcript_sha256": "", "attempts": 1}
    failed = extractors.ExtractorUnavailable("the extractor is unreachable", url=url)
    assert asyncio.run(ingest_run._after_failure(job, failed)) == "pending"
    assert (saved[-1]["error_code"], saved[-1]["attempts"]) == ("dependency_hold", 0)
    held = dependency_holds.service_held(url)
    assert held is not None and dependency_holds.held_shared() is None

    read: list[int] = []

    async def due(*a: Any, **k: Any) -> list[dict[str, Any]]:
        read.append(1)
        return []

    async def refused() -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(ingest_jobs, "due", due)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    pass_context.begin("knowledge_ingest")
    try:
        asyncio.run(ingest_worker.run_pass())
    finally:
        pass_context.clear()
    assert read == [1], "document ingest reads its queue"

    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z")]
    asyncio.run(source_sync.run_sync())
    assert _detail(world)["status"] == "ok" and _fetched(world, "doc1") == 1

    dependency_holds.service_answered(url)  # the transcriber served a call
    assert dependency_holds.service_held(url) is None
