"""`/v1/health` answers without a token, so an error it shows is the error's kind (or
a Loom error's code and message); the driver's text, which can carry a statement or
the server's address, goes to the server log. CH-free."""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from typing import Any

import pytest

from server import boot, health
from server.settings import settings

_DRIVER_TEXT = "Code: 210. Connection refused (ch-internal-7:9440) SELECT 1 AS one"


class _DownCH:
    async def query_one(self, *a: Any, **k: Any) -> Any:
        raise RuntimeError(_DRIVER_TEXT)

    async def query_all(self, *a: Any, **k: Any) -> Any:
        raise RuntimeError(_DRIVER_TEXT)


def test_an_unanswered_ping_names_the_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.core.ch as ch_mod

    monkeypatch.setattr(ch_mod, "get_client", lambda: _DownCH())
    assert asyncio.run(health._ping_clickhouse()) == (False, "RuntimeError")


def test_the_ping_runs_under_a_readiness_checks_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    import server.core.ch as ch_mod

    bounds: list[float] = []

    class _Answers:
        async def query_one(self, *a: Any, **k: Any) -> Any:
            bounds.append(ch_mod.statement_timeout_var.get())
            return {"one": 1}

    monkeypatch.setattr(settings, "readiness_check_timeout_s", 1.5)
    monkeypatch.setattr(ch_mod, "get_client", lambda: _Answers())
    assert asyncio.run(health._ping_clickhouse()) == (True, None)
    assert bounds == [1.5]


def test_the_pings_wait_covers_what_the_statement_deadline_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reconnect runs under the driver's own timeouts, outside the statement's deadline:
    the ping stops waiting for the whole call at the bound, and names it as a statement
    cut at its deadline is named."""
    import server.core.ch as ch_mod

    class _Unbounded:
        async def query_one(self, *a: Any, **k: Any) -> Any:
            await asyncio.sleep(5)

    monkeypatch.setattr(settings, "readiness_check_timeout_s", 0.05)
    monkeypatch.setattr(ch_mod, "get_client", lambda: _Unbounded())
    assert asyncio.run(health._ping_clickhouse()) == (False, "BACKEND_TIMEOUT")


class _SlowDriver:
    """A driver whose statements answer after `seconds`."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    async def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        await asyncio.sleep(self.seconds)
        return SimpleNamespace(column_names=("one",), result_rows=[(1,)])

    async def close(self) -> None:
        return None


def _store(monkeypatch: pytest.MonkeyPatch, driver: Any, bound: float) -> Any:
    """The ClickHouse client over `driver`, with `bound` as a readiness check's bound and
    no readiness check registered."""
    import server.core.ch as ch_mod
    from server.core import readiness

    ch = ch_mod.CHClient()
    ch._client = driver
    monkeypatch.setattr(ch_mod, "get_client", lambda: ch)
    monkeypatch.setattr(settings, "readiness_check_timeout_s", bound)
    monkeypatch.setattr(readiness, "_CHECKS", {})
    return ch


def _get_health(path: str = "/v1/health") -> Any:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    health.attach(app)
    return TestClient(app).get(path)


def test_a_ping_slower_than_the_bound_answers_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """A store that stops answering fails the ping at a readiness check's bound, long
    before the read deadline, so a monitor sees the outage while it lasts."""
    _store(monkeypatch, _SlowDriver(seconds=1.25), bound=0.05)

    answer = _get_health()

    assert answer.status_code == 503
    body = answer.json()
    assert (body["ch_ok"], body["ch_error"]) == (False, "BACKEND_TIMEOUT")


class _AnswersTogether:
    """A driver whose statements answer once two are in flight. Statements sent in turn
    never reach two: the first waits out its bound."""

    def __init__(self) -> None:
        self.in_flight = 0
        self.most_in_flight = 0
        self.both = asyncio.Event()

    async def query(self, sql: str, parameters: Any = None, settings: Any = None) -> Any:
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        if self.in_flight == 2:
            self.both.set()
        try:
            await self.both.wait()
        finally:
            self.in_flight -= 1
        return SimpleNamespace(column_names=("one",), result_rows=[(1,)])

    async def close(self) -> None:
        return None


def test_the_ping_and_a_check_that_reads_the_store_wait_side_by_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The route sends the ping and the checks' reads together, so under a store that
    stops answering the 503 comes after one bound, not after the ping's and then the
    `keeper` check's. Fails when the route waits for one before it starts the other: the
    first statement then never answers and is cut at the bound."""
    from server.core import readiness

    driver = _AnswersTogether()
    ch = _store(monkeypatch, driver, bound=5.0)  # only statements sent in turn wait it out
    readiness.register("keeper", boot._keeper_check(ch), required=False, ttl_s=5.0)

    answer = _get_health()

    assert driver.most_in_flight == 2
    body = answer.json()
    assert (answer.status_code, body["ch_ok"]) == (200, True)
    assert body["readiness"]["checks"]["keeper"] == {"ok": True, "required": False}


def test_the_rate_limiter_and_the_workers_blocks_name_the_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.core.ratelimit as rl
    from server.workers import child

    def _boom() -> Any:
        raise RuntimeError(_DRIVER_TEXT)

    monkeypatch.setattr(rl, "get_limiter", _boom)
    monkeypatch.setattr(child, "current_runner", _boom)
    assert health._ratelimit_block() == {"error": "RuntimeError"}
    assert health._workers_blocks(figures=True)["workers"] == {"error": "RuntimeError"}


def test_an_unreadable_ledger_and_deployment_config_name_the_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.core.ch as ch_mod
    from server.core import deployment_config
    from server.core.schema import status

    monkeypatch.setattr(ch_mod, "get_client", lambda: _DownCH())
    monkeypatch.setattr(status, "_cache", {"at": 0.0, "value": None})
    assert asyncio.run(status.schema_status(ttl_s=0))["error"] == "RuntimeError"

    async def _read(ch: Any) -> Any:
        raise RuntimeError(_DRIVER_TEXT)

    monkeypatch.setattr(settings, "deployment", True)
    monkeypatch.setattr(deployment_config, "read_published", _read)
    monkeypatch.setitem(deployment_config.STATE, "error", "")
    asyncio.run(deployment_config.check(_DownCH()))
    assert deployment_config.STATE["error"] == "RuntimeError"


def test_a_constraint_problem_quotes_the_setting_or_nothing() -> None:
    from server.observability.problems import _constraint_message

    assert (
        _constraint_message(
            "Code: 452. Setting max_execution_time shouldn't be greater than 30. (X)"
        )
        == "Setting max_execution_time shouldn't be greater than 30"
    )
    assert _constraint_message(_DRIVER_TEXT) == "a setting constraint"


def test_a_sandbox_layout_refusal_names_no_host_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import sandbox

    path = "/srv/loom-data/mirrors/acme.git"
    monkeypatch.setattr(
        sandbox, "layout_refusal", lambda: f"sandbox: {path} is inside Loom's data; refusing"
    )
    monkeypatch.setattr(sandbox, "sandbox_state", lambda: True)
    monkeypatch.setattr(settings, "code_ingest_enabled", True)
    problems = health._health_provider_fields(ch_ok=True)["problems"]
    text = str(problems)
    assert "repo_sandbox_layout_refused" in text and path not in text


def test_the_sandbox_readiness_check_names_no_host_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """`/v1/health/ready` answers without a token: the same fixed sentence."""
    from server.code.app.index import sandbox

    monkeypatch.setattr(settings, "code_sandbox_required", True)
    monkeypatch.setattr(
        sandbox, "layout_refusal", lambda: "sandbox: /srv/loom-data/x is inside Loom's data"
    )
    check = sandbox.readiness_check()
    assert not check.ok and check.reason == sandbox.LAYOUT_REFUSED
    assert "/srv" not in check.reason


@pytest.mark.parametrize("caller", ["anyone", "a platform admin", "auth off"])
def test_the_workers_block_shows_no_pass_text(monkeypatch: pytest.MonkeyPatch, caller: str) -> None:
    """An in-process supervisor's rows carry the registry's: `/v1/health` keeps the
    error's class, never a pass's text, and an outcome's numbers, which count every org's
    rows, only for a platform admin and with auth off. Fails when any other caller reads
    them, or when either of those two does not."""
    from server.workers import child

    class _Runner:
        def status(self) -> list[dict[str, object]]:
            return [
                {
                    "name": "memory_expiry_sweep",
                    "last_error": f"RuntimeError: {_DRIVER_TEXT}",
                    "last_error_kind": "RuntimeError",
                    "consecutive_failures": 1,
                    "last_outcome": {"scanned": 3, "stopped": "other-org/ns 2026-11-01"},
                }
            ]

    monkeypatch.setattr(child, "current_runner", lambda: _Runner())
    auth_on = caller != "auth off"
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: auth_on)
    admin = caller == "a platform admin"
    blocks = health._included_blocks(
        {"workers"}, platform_admin=admin, figures=health._figures_shown(admin)
    )
    (row,) = blocks["workers"]
    assert "last_error" not in row and row["last_error_kind"] == "RuntimeError"
    assert row["consecutive_failures"] == 1
    if caller == "anyone":
        assert "last_outcome" not in row
    else:
        assert row["last_outcome"] == {"scanned": 3}


@pytest.mark.parametrize("caller", ["anyone", "a platform admin", "auth off"])
def test_the_postgres_block_counts_every_orgs_backlog_only_for_a_platform_admin(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """`/v1/health?include=postgres` counts the deliveries every org owes. Fails when any
    caller but a platform admin reads a parked count or a backlog's pending or parked rows
    while auth is on, or the route reads a parked count for one, or when either of those
    two does not read them; the acknowledgement and each source's ages go to every caller."""
    from server.core import pg, pg_mirrors, pg_profile
    from server.knowledge.store import pg_documents
    from server.memory.store import pg_memory

    counted: list[str] = []

    def count(name: str, n: int) -> Any:
        async def read() -> int:
            counted.append(name)
            return n

        return read

    async def standby() -> str:
        return "sync"

    async def backlog() -> dict[str, dict[str, Any]]:
        reading = {"pending": 417, "parked": 3, "oldest_age_s": 1.5, "capped": False}
        return {"memory": {**reading, "reading_age_s": 0.2}}

    async def answers() -> bool:
        return True

    async def caller_auth(request: Any) -> Any:
        return SimpleNamespace() if caller == "a platform admin" else None

    _store(monkeypatch, _SlowDriver(seconds=0), bound=5.0)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(health, "_pg_ok", answers)
    monkeypatch.setattr(health, "_platform_admin", caller_auth)
    monkeypatch.setattr(pg_profile, "standby_now", standby)
    monkeypatch.setattr(pg_memory, "parked_count", count("deliveries", 11))
    monkeypatch.setattr(pg_memory, "parked_audits_count", count("audits", 12))
    monkeypatch.setattr(pg_documents, "parked_count", count("documents", 13))
    monkeypatch.setattr(pg_mirrors, "parked_count", count("mirrors", 14))
    monkeypatch.setattr(health, "_backlog", backlog)
    auth_on = caller != "auth off"
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: auth_on)

    answer = _get_health("/v1/health?include=postgres")

    assert answer.status_code == 200
    block = answer.json()["postgres"]
    if caller == "anyone":
        assert block == {
            "standby": "sync",
            "backlog": {"memory": {"oldest_age_s": 1.5, "reading_age_s": 0.2}},
            "figures": "withheld",
        }
        assert counted == []
    else:
        assert block["backlog"]["memory"]["pending"] == 417
        assert [block[f"parked_{k}"] for k in ("deliveries", "audits")] == [11, 12]
        assert "figures" not in block


# What this process counted, each count of work a figure of eight digits, which no pid,
# port or age in the answer spells. The span processor and the retrieval judge have
# counted no failure, every other block one.
_LLM_CACHE = {
    "hits": 73_015_291,
    "misses": 512,
    "errors": 2,
    "saved_usd": 41.25,
    "hit_ms_p50": 1.5,
    "hit_ms_max": 9.0,
    "table": "llm_cache",
}
_EMBEDDING_CACHE = {
    "size": 883,
    "hits": 61_018_447,
    "misses": 417,
    "shared_hits": 95,
    "shared_misses": 33,
    "shared_errors": 1,
}
_SPANS = {"attached": True, "forwarded": 90_210_553, "dropped": 77_613_902, "errors": 0}
_CIRCUIT = {"state": "closed", "consecutive_failures": 0, "dropped_while_open": 1}
_SCORES = {
    "enabled": True,
    "queued": 14,
    "posted": 55_214_086,
    "failed": 2,
    "dropped_queue_full": 0,
    "dropped_breaker_open": 1,
    "dropped_shutdown": 0,
    "worker_running": True,
}
_JUDGE = {
    "enabled": True,
    "sample_rate": 0.1,
    "queued": 4,
    "judged": 61_093_317,
    "dropped_queue_full": 0,
    "dropped_shutdown": 0,
    "dropped_llm_disabled": 0,
    "worker_running": True,
}
_AGENT_EVENTS = {
    "queued": 37,
    "dropped_queue_full": 0,
    "dropped_flush_failed": 1,
    "dropped_batch_repeat": 0,
    "batch_repeats": 2,
}
_STREAM = {"queued": 11, "dropped": {"flush_failed": {"budget_violation": 1}}}
_AUDIT = {"dropped": 24_681_357, "by_event_type": {"memory.set": 24_681_357}}
_ANSWER_JUDGE = {
    "enabled": True,
    "ready": True,
    "reason": "",
    "fingerprint": "judge-fp",
    "sample_rate": 0.2,
    "queued": 6,
    "judged": 44_170_829,
    "skipped": {"rate": 17_669_041, "queue_full": 1},
    "dropped_shutdown": 0,
    "worker_running": True,
}
_MIRRORS = {
    "ready": 33_016_758,
    "cloning": 2,
    "failed": {"git clone failed (exit 128)": 4},
    "absent": {"names no remote to clone": 5},
    "unpinned_merges": 6,
}
# The counts no withheld block, nor the problem list read with it, may spell.
_WORK_COUNTS = (
    73_015_291,
    61_018_447,
    90_210_553,
    77_613_902,
    55_214_086,
    61_093_317,
    24_681_357,
    44_170_829,
    17_669_041,
    33_016_758,
)
_WITHHELD = {"figures": "withheld"}


def _counted_as(monkeypatch: pytest.MonkeyPatch, caller: str) -> None:
    """Health over a ClickHouse that answers at once, for `caller`: `anyone` (auth on, no
    platform admin), `a platform admin` or `auth off`."""

    async def caller_auth(request: Any) -> Any:
        return SimpleNamespace() if caller == "a platform admin" else None

    _store(monkeypatch, _SlowDriver(seconds=0), bound=5.0)
    monkeypatch.setattr(health, "_platform_admin", caller_auth)
    auth_on = caller != "auth off"
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: auth_on)


def _spelled(text: str) -> list[int]:
    """The counts of `_WORK_COUNTS` the answer's `text` spells anywhere: a block, a problem
    or a readiness reason. Each has eight digits or more, which no pid, age or hex id of
    the answer can hold, so a match is a leak."""
    return [n for n in _WORK_COUNTS if str(n) in text]


@pytest.mark.parametrize("caller", ["anyone", "a platform admin", "auth off"])
def test_the_work_done_for_every_org_is_counted_only_for_a_platform_admin(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """`?include=llm_cache,embedding_cache,langfuse,events` count the work this process did
    for every org. Fails when any caller but a platform admin reads such a count (a cache's
    hits, misses, entries or `saved_usd`, the spans forwarded or dropped, scores posted or
    searches judged, a queue's depth) or a count of failures or drops (the audit rows lost
    among them, in the block or the `audit_writes_dropped` problem) while auth is on, when
    such a caller reads no `failures_seen` flag in place of the failure counts, or when a
    platform admin or anyone with auth off does not read every count."""
    import server.observability as observability
    from server.embedding import _cache as embedding_cache
    from server.llm import cache as llm_cache
    from server.observability import audit, events_stream, langfuse_scores, otel, retrieval_judge

    _counted_as(monkeypatch, caller)
    monkeypatch.setattr(llm_cache, "stats", lambda: dict(_LLM_CACHE))
    monkeypatch.setattr(embedding_cache, "stats", lambda: dict(_EMBEDDING_CACHE))
    monkeypatch.setattr(otel, "langfuse_processor_status", lambda: dict(_SPANS))
    monkeypatch.setattr(langfuse_scores, "circuit_status", lambda: dict(_CIRCUIT))
    monkeypatch.setattr(langfuse_scores, "status", lambda: dict(_SCORES))
    monkeypatch.setattr(retrieval_judge, "status", lambda: dict(_JUDGE))
    monkeypatch.setattr(
        observability, "get_emitter", lambda: SimpleNamespace(stats=lambda: dict(_AGENT_EVENTS))
    )
    monkeypatch.setattr(events_stream, "stats", lambda: dict(_STREAM))
    monkeypatch.setattr(audit, "stats", lambda: dict(_AUDIT))
    monkeypatch.setattr(settings, "langfuse_url", "")

    answer = _get_health("/v1/health?include=llm_cache,embedding_cache,langfuse,events")

    assert answer.status_code == 200
    body = answer.json()
    blocks = {k: body[k] for k in ("llm_cache", "embedding_cache", "langfuse", "events")}
    (lost,) = [p for p in body["problems"] if p["code"] == "audit_writes_dropped"]
    langfuse = {
        "configured": False,
        "circuit": _CIRCUIT,
        "span_processor": _SPANS,
        "scores": _SCORES,
        "retrieval_judge": _JUDGE,
    }
    events = {"agent_events": _AGENT_EVENTS, "stream": _STREAM, "audit": _AUDIT}
    if caller != "anyone":
        assert blocks == {
            "llm_cache": _LLM_CACHE,
            "embedding_cache": _EMBEDDING_CACHE,
            "langfuse": langfuse,
            "events": events,
        }
        assert "24681357 audit rows" in lost["message"]
        return
    assert _spelled(answer.text) == []
    assert blocks == {
        "llm_cache": {"hit_ms_p50": 1.5, "hit_ms_max": 9.0, "table": "llm_cache"}
        | {"failures_seen": True, **_WITHHELD},
        "embedding_cache": {"failures_seen": True, **_WITHHELD},
        "langfuse": {
            "configured": False,
            "circuit": {"state": "closed", "failures_seen": True},
            "span_processor": {"attached": True, "failures_seen": False},
            "scores": {"enabled": True, "worker_running": True, "failures_seen": True},
            "retrieval_judge": {
                "enabled": True,
                "sample_rate": 0.1,
                "worker_running": True,
                "failures_seen": False,
            },
            **_WITHHELD,
        },
        "events": {
            "agent_events": {"failures_seen": True},
            "stream": {"failures_seen": True},
            "audit": {"failures_seen": True},
            **_WITHHELD,
        },
    }
    assert lost["message"].startswith("This process could not write audit rows since it")


@pytest.mark.parametrize("caller", ["anyone", "a platform admin", "auth off"])
def test_the_answer_judge_and_the_mirrors_are_counted_only_for_a_platform_admin(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """The default answer's `answer_judge` counts every org's answers judged and skipped,
    and `?include=mirrors` the repositories every org configured, by state. Fails when any
    caller but a platform admin reads such a count while auth is on, when such a caller
    loses the judge's state or reads no flag for a mirror cloning, a failing clone or a lost
    answer, or when a platform admin or anyone with auth off does not read every count."""
    from server.assistant.app import answer_judge
    from server.code.app.index import mirrors

    _counted_as(monkeypatch, caller)
    monkeypatch.setattr(answer_judge, "status", lambda: dict(_ANSWER_JUDGE))
    monkeypatch.setattr(mirrors, "mirror_status", lambda: dict(_MIRRORS))
    monkeypatch.setattr(settings, "code_intel_enabled", True)

    answer = _get_health("/v1/health?include=mirrors")

    assert answer.status_code == 200
    body = answer.json()
    if caller != "anyone":
        assert (body["answer_judge"], body["mirrors"]) == (_ANSWER_JUDGE, _MIRRORS)
        return
    assert _spelled(answer.text) == []
    assert body["answer_judge"] == {
        "enabled": True,
        "ready": True,
        "reason": "",
        "fingerprint": "judge-fp",
        "sample_rate": 0.2,
        "worker_running": True,
        "failures_seen": True,
        **_WITHHELD,
    }
    assert body["mirrors"] == {"cloning": True, "failing": True, **_WITHHELD}


@pytest.mark.parametrize(
    ("skipped", "dropped_shutdown", "seen"),
    [
        ({"rate": 17_669_041, "unready": 3}, 0, False),
        ({"rate": 17_669_041, "error": 1}, 0, True),
        ({"rate": 17_669_041}, 2, True),
    ],
    ids=["unsampled-and-unready", "error", "shutdown"],
)
def test_the_answer_judge_has_seen_failures_only_for_answers_it_lost(
    monkeypatch: pytest.MonkeyPatch, skipped: dict[str, int], dropped_shutdown: int, seen: bool
) -> None:
    """A skip at the sample rate or while unready is the judge working as set; an answer
    skipped on an error, or dropped at shutdown, is a failure seen."""
    from server.assistant.app import answer_judge

    _counted_as(monkeypatch, "anyone")
    status = {**_ANSWER_JUDGE, "skipped": skipped, "dropped_shutdown": dropped_shutdown}
    monkeypatch.setattr(answer_judge, "status", lambda: dict(status))

    assert _get_health().json()["answer_judge"]["failures_seen"] is seen


@pytest.mark.parametrize(
    ("status", "withheld"),
    [
        (
            {"ready": 33_016_758, "cloning": 0, "failed": {}, "absent": {}, "unpinned_merges": 0},
            {"cloning": False, "failing": False, **_WITHHELD},
        ),
        ({"history": "none"}, {"history": "none"}),
    ],
    ids=["quiet", "history-off"],
)
def test_a_withheld_mirrors_block_reads_the_state_alone(
    monkeypatch: pytest.MonkeyPatch, status: dict[str, Any], withheld: dict[str, Any]
) -> None:
    """With nothing cloning and no clone failing, both flags are false; with history off the
    block carries no count, so it is served as it is."""
    from server.code.app.index import mirrors

    _counted_as(monkeypatch, "anyone")
    monkeypatch.setattr(mirrors, "mirror_status", lambda: dict(status))
    monkeypatch.setattr(settings, "code_intel_enabled", True)

    assert _get_health("/v1/health?include=mirrors").json()["mirrors"] == withheld


@pytest.mark.parametrize("caller", ["anyone", "a platform admin", "auth off"])
def test_the_problem_list_counts_every_orgs_repositories_only_for_a_platform_admin(
    monkeypatch: pytest.MonkeyPatch, caller: str
) -> None:
    """Fails when any caller but a platform admin reads, in `/v1/health`'s problem list
    while auth is on, how many repositories every org holds that nothing indexes, or whose
    memory links or document anchors trail, or when a platform admin or anyone with auth
    off does not. Each problem keeps its code and severity for everyone."""
    from server.code.app.index import ingest_trigger
    from server.knowledge.app import anchor_lag
    from server.memory.app import code_link_lag

    _counted_as(monkeypatch, caller)
    monkeypatch.setattr(settings, "code_ingest_enabled", False)
    monkeypatch.setattr(ingest_trigger, "untriggered", lambda: 41_352_760)
    monkeypatch.setattr(code_link_lag, "behind", lambda: 52_817_093)
    monkeypatch.setattr(anchor_lag, "behind", lambda: 63_904_128)

    body = _get_health().json()

    codes = ("code_repos_untriggered", "memory_links_behind", "document_anchors_behind")
    found = {p["code"]: p for p in body["problems"] if p["code"] in codes}
    assert {c: found[c]["severity"] for c in codes} == {
        "code_repos_untriggered": "error",
        "memory_links_behind": "warn",
        "document_anchors_behind": "warn",
    }
    text = json.dumps(list(found.values()))
    counts = ["41352760", "52817093", "63904128"]
    assert [n for n in counts if n in text] == ([] if caller == "anyone" else counts)


def test_a_polled_failure_is_logged_once_a_minute(caplog: pytest.LogCaptureFixture) -> None:
    """Any caller can poll `/v1/health`: the driver's text is not logged per poll."""
    with caplog.at_level("WARNING", logger="server.health"):
        for _ in range(3):
            assert health._shown_error(RuntimeError(_DRIVER_TEXT), "the ping") == "RuntimeError"
    assert sum("the ping failed" in r.getMessage() for r in caplog.records) == 1


def test_an_unreached_analysis_probe_shows_no_driver_text(monkeypatch: pytest.MonkeyPatch) -> None:
    # A probe that could not reach ClickHouse is no finding: health shows no
    # analysis problem (the replica answers OVERLOADED), and the driver's text
    # goes to the log only.
    from server.insights.app import analysis
    from server.observability import problems

    async def down() -> Any:
        raise RuntimeError(_DRIVER_TEXT)

    monkeypatch.setattr(analysis, "_ready", None)
    monkeypatch.setattr(analysis, "_problem", "")
    monkeypatch.setattr(analysis, "_unreached_kind", "")
    monkeypatch.setattr(analysis, "_unreached_since", 0.0)
    monkeypatch.setattr(analysis.store, "sealed_secrets", down)
    asyncio.run(analysis.reprobe())
    ok, error, _ = analysis.analysis_state()
    shown = problems._analysis_problems(
        settings, problems.HealthState(analysis_ok=ok, analysis_error=error)
    )
    assert shown == [] and "ch-internal-7" not in error


def test_a_replica_that_reads_no_document_set_shows_no_driver_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ClickHouse refuses both forms: health shows the finding's own words, and the
    # driver's text goes to the log only.
    from server.insights.app import analysis
    from server.insights.domain import analysis as boundary
    from server.observability import problems

    async def refused(*_: Any, **__: Any) -> Any:
        raise RuntimeError("Code: 164. DB::Exception: (ch-internal-7:9440) READONLY")

    monkeypatch.setattr(analysis, "_loaded", (bytes(range(32)), "pw"))
    monkeypatch.setattr(analysis, "_setting_names", boundary.SettingNames("SQL_"))
    monkeypatch.setattr(analysis, "_doc_set_form", None)
    monkeypatch.setattr(analysis.store, "count_doc_set_probe", refused)
    asyncio.run(analysis._probe_doc_set_form())
    assert analysis.doc_set_form() == "none"
    (shown,) = problems._analysis_problems(
        settings, problems.HealthState(analysis_ok=True, analysis_doc_set_form="none")
    )
    assert shown.code == "analysis_doc_sets_unavailable"
    assert "ch-internal-7" not in f"{shown.message} {shown.fix}"


@pytest.mark.parametrize("manages", [False, True])
def test_an_extra_analyst_grant_names_no_database(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, manages: bool
) -> None:
    # With access management the write is stubbed out, so the grant survives it
    # and the second probe's answer is the one shown.
    from server.insights.app import analysis
    from server.insights.domain import analysis as boundary
    from server.observability import problems

    async def run(sql: str, **_: Any) -> Any:
        if (
            sql.startswith("SELECT count()")
            and "system." not in sql
            and not re.search(r"\.agent_events(?:_private)?(?:\s|$)", sql)
        ):
            return [], [], [(1,)] if boundary.CANARY_TABLE in sql else [(0,)]
        raise RuntimeError("Code: 497. DB::Exception: Not enough privileges")

    async def returns(value: Any, *_: Any, **__: Any) -> Any:
        return value

    foreign = ("*", "GRANT SELECT ON otherdb.payroll TO loom_analyst")
    monkeypatch.setattr(analysis, "_ready", None)
    monkeypatch.setattr(analysis, "_problem", "")
    monkeypatch.setattr(analysis, "_fix", "")
    monkeypatch.setattr(analysis, "_loaded", (bytes(32), "pw"))
    monkeypatch.setattr(analysis, "_setting_names", boundary.SettingNames("SQL_"))
    monkeypatch.setattr(analysis.store, "target_database", lambda: "`loom`")
    monkeypatch.setattr(analysis.store, "sealed_secrets", lambda: returns(None))
    monkeypatch.setattr(analysis.store, "run_statement", run)
    monkeypatch.setattr(
        analysis.store, "own_version", lambda *_, **__: returns(boundary.ENTITY_VERSION)
    )
    monkeypatch.setattr(analysis, "_signed_only", lambda *_: returns(True))
    monkeypatch.setattr(
        analysis.store,
        "own_grants",
        lambda **_: returns(frozenset(boundary.allowed_columns()) | {foreign}),
    )
    monkeypatch.setattr(analysis.store, "can_manage_access", lambda: returns(manages))
    monkeypatch.setattr(analysis, "_write_under_lease", lambda: returns(("", "")))
    asyncio.run(analysis.reprobe())
    ok, error, _ = analysis.analysis_state()
    shown = problems._analysis_problems(
        settings, problems.HealthState(analysis_ok=ok, analysis_error=error)
    )
    assert shown and "grants outside the allowlist" in shown[0].message
    assert "payroll" not in shown[0].message
    assert any("payroll" in r.message for r in caplog.records)


def test_health_shows_the_analysis_finding_with_its_own_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.insights.app import analysis

    monkeypatch.setattr(analysis, "_ready", False)
    monkeypatch.setattr(analysis, "_problem", "writing or probing loom_analyst failed: Code 36")
    monkeypatch.setattr(analysis, "_fix", "the fix for code 36")
    problems = health._health_provider_fields(ch_ok=True)["problems"]
    (shown,) = [p for p in problems if p["code"] == "analysis_user_failing"]
    assert shown["fix"] == "the fix for code 36"
