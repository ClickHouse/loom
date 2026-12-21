"""knowledge.source.sync_now with `retry`: a request that gives a source's items given up
with the named failure classes one more try in its next full listing, and how a new
request merges with one already waiting (`sources.request_over`)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from pydantic import ValidationError as ModelError

from server.auth.authz import Role
from server.core.errors import AuthInsufficientError, ValidationError
from server.knowledge.api.models_sources import KnowledgeSourceSyncNowInput
from server.knowledge.app import source_sync
from server.knowledge.app import sources as app
from server.knowledge.domain import failures
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.principals import acting_as
from tests.unit.test_knowledge_source_sync import _source
from tests.unit.test_knowledge_sources import NS, ORG, _add, _auth, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import no_grant_reads as no_grant_reads  # the fixture

SPENT = failures.GIVE_UP_PASSES
WAITS = {
    "a": ["r", SPENT, "http_503"],
    "b": ["r", SPENT, "write_failed:BackendTimeoutError"],
    "c": ["r", SPENT, "write_refused:TOO_LARGE"],
    "d": ["r", 1, "http_503"],
}


def _body(**kw: Any) -> KnowledgeSourceSyncNowInput:
    return KnowledgeSourceSyncNowInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _detail(fake: _Store) -> dict[str, Any]:
    return dict(json.loads(fake.states["design-decks"]["detail"]))


def _with_waits(fake: _Store, **detail: Any) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    fake.states["design-decks"] = {
        "state_value": "2026-01-01T00:00:00.000Z",
        "detail": json.dumps({"file_waits": WAITS, **detail}),
    }


@pytest.mark.parametrize(
    "retry",
    [[], ["item", "item"], ["other"], ["item", "dependency", "item"]],
    ids=["empty", "twice", "unknown", "three"],
)
def test_retry_names_one_or_both_classes_once(retry: list[str]) -> None:
    with pytest.raises(ModelError):
        _body(retry=retry)


def test_a_retry_request_records_its_classes_and_counts_what_it_requeues(fake: _Store) -> None:
    _with_waits(fake)
    out = asyncio.run(app.handle_knowledge_source_sync_now(_body(retry=["dependency"])))
    assert out.requeued == {"dependency": 2}
    detail = _detail(fake)
    assert (detail["full"], detail["retry_classes"]) == (True, ["dependency"])
    assert detail["requested_at"] and detail["file_waits"] == WAITS, "nothing reset yet"


def test_a_plain_request_answers_no_requeued_count(fake: _Store) -> None:
    _with_waits(fake)
    out = asyncio.run(app.handle_knowledge_source_sync_now(_body()))
    assert out.requeued is None and _detail(fake)["retry_classes"] == []


@pytest.mark.parametrize(
    "kw", [{"full": True}, {"accept_absent": True}], ids=["full", "accept-absent"]
)
def test_retry_never_rides_with_a_full_request(fake: _Store, kw: dict[str, Any]) -> None:
    _with_waits(fake)
    with pytest.raises(ValidationError) as e:
        asyncio.run(app.handle_knowledge_source_sync_now(_body(retry=["item"], **kw)))
    assert e.value.extra.get("field") == "retry"
    assert "requested_at" not in _detail(fake)


def test_retry_is_refused_for_a_source_a_worker_syncs(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_waits(fake)
    monkeypatch.setattr(app.domain, "is_worker_source", lambda src: True)
    with pytest.raises(ValidationError):
        asyncio.run(app.handle_knowledge_source_sync_now(_body(retry=["item"])))


@pytest.mark.usefixtures("no_grant_reads")
def test_retry_is_a_namespace_administrator_s(fake: _Store) -> None:
    """A writer of the namespace is refused with the scope refusal's 403 and records no
    request; an administrator's call is the one that records it."""
    _with_waits(fake)
    with acting_as(_auth(Role.WRITER)), pytest.raises(AuthInsufficientError) as e:
        asyncio.run(app.handle_knowledge_source_sync_now(_body(retry=["item"])))
    assert e.value.status_code == 403
    assert str(e.value).startswith("a namespace administrator re-queues a source's failed items")
    assert "requested_at" not in _detail(fake)
    with acting_as(_auth(Role.ADMIN)):
        out = asyncio.run(app.handle_knowledge_source_sync_now(_body(retry=["item"])))
    assert out.requeued == {"item": 1} and _detail(fake)["retry_classes"] == ["item"]


_PLAIN = {"requested_at": "t0", "full": False}
_FULL = {"requested_at": "t0", "full": True}


def _retrying(*classes: str) -> dict[str, Any]:
    return {"requested_at": "t0", "full": True, "retry_classes": list(classes), "retry_for": "t0"}


@pytest.mark.parametrize(
    ("waiting", "full", "retry", "made"),
    [
        # None waiting, or a plain one: the new request (a retry request lists in full).
        ({}, False, [], (False, [])),
        ({}, True, [], (True, [])),
        ({}, False, ["item"], (True, ["item"])),
        (_PLAIN, False, ["dependency"], (True, ["dependency"])),
        # A plain full request waiting stands: it resets every wait.
        (_FULL, False, ["item"], None),
        (_FULL, True, [], None),
        (_FULL, False, [], None),
        # A retry request waiting: a plain full request replaces it, a new class joins it.
        (_retrying("item"), True, [], (True, [])),
        (_retrying("item"), False, ["dependency"], (True, ["dependency", "item"])),
        (_retrying("item"), False, ["item"], None),
        (_retrying("dependency", "item"), False, ["item"], None),
        (_retrying("item"), False, [], None),
    ],
)
def test_a_new_request_never_narrows_the_one_waiting(
    waiting: dict[str, Any], full: bool, retry: list[str], made: tuple[bool, list[str]] | None
) -> None:
    change = app.request_over(waiting, full=full, retry=retry)
    if made is None:
        assert change is None
        return
    assert change is not None and change["requested_at"] != "t0"
    assert (change["full"], change["retry_classes"]) == made


def test_requeued_counts_the_given_up_items_of_each_class_asked() -> None:
    src = _source()
    counted = asyncio.run(app._requeued(src, {"file_waits": WAITS}, ["item", "dependency"]))
    assert counted == {"item": 1, "dependency": 2}
    assert asyncio.run(app._requeued(src, {}, ["item"])) == {"item": 0}


def _mirrored(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> KnowledgeSource:
    """A mirrored source: its namespace row holds only its request, its waits are under
    the mirror."""
    from server.knowledge.app import mirrors

    asyncio.run(app.handle_knowledge_source_add(_add()))
    src = fake.rows[(ORG, NS, "design-decks")]
    fake.states["design-decks"] = {"state_value": "", "detail": "{}"}
    fake.states[src.source_id] = {
        "state_value": "2026-01-01T00:00:00.000Z",
        "detail": json.dumps({"file_waits": WAITS}),
    }

    async def live_mirror(org: str, ns: str) -> str:
        return "acme-mirror"

    monkeypatch.setattr(app.domain, "mirror_synced", lambda s: True)
    monkeypatch.setattr(mirrors, "live_mirror", live_mirror)
    monkeypatch.setattr(source_sync, "store", fake)  # `mirror_state` reads it there
    return src


def test_a_retry_request_for_a_mirrored_source_counts_the_waits_under_its_mirror(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mirrored(fake, monkeypatch)
    out = asyncio.run(app.handle_knowledge_source_sync_now(_body(retry=["dependency"])))
    assert out.requeued == {"dependency": 2}
    assert _detail(fake)["retry_classes"] == ["dependency"]


def _granted(turn: source_sync.TurnResult) -> set[str]:
    """The files the turn's start gave one more try: given up, now one pass short of it."""
    return {i for i, w in turn.waits.items() if w[1] == SPENT - 1 and WAITS[i][1] == SPENT}


def test_a_mirrored_turn_retries_the_classes_its_namespace_row_asks_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import source_sync_mirror

    async def mirror_state(src: KnowledgeSource, mirror: str) -> dict[str, str]:
        return {"detail": json.dumps({"file_waits": WAITS})}

    monkeypatch.setattr(source_sync, "mirror_state", mirror_state)
    own = asyncio.run(
        source_sync_mirror.own_state(_source(), "acme-mirror", _retrying("dependency"))
    )
    assert (own["retry_classes"], own["retry_for"]) == (["dependency"], "t0")
    turn = source_sync.TurnResult()
    source_sync.start_waits(turn, own)
    assert _granted(turn) == {"a", "b"} and turn.waits["c"] == WAITS["c"]


def test_a_retry_request_s_turn_retries_only_its_classes_and_keeps_the_rest() -> None:
    turn = source_sync.TurnResult()
    source_sync.start_waits(turn, {"file_waits": WAITS, **_retrying("dependency")})
    assert _granted(turn) == {"a", "b"} and turn.waits_reset_for == "t0"
    assert turn.waits == {
        "a": ["r", SPENT - 1, "http_503"],
        "b": ["r", SPENT - 1, "write_failed:BackendTimeoutError"],
        "c": WAITS["c"],
        "d": WAITS["d"],
    }
    # Once its turn ran, the same request grants nothing more.
    again = source_sync.TurnResult()
    source_sync.start_waits(
        again, {"file_waits": WAITS, "waits_reset_for": "t0", **_retrying("dependency")}
    )
    assert not _granted(again) and again.waits == WAITS


def test_a_plain_full_request_s_turn_resets_every_wait() -> None:
    turn = source_sync.TurnResult()
    source_sync.start_waits(turn, {"file_waits": WAITS, **_FULL})
    assert turn.waits == {}


def test_a_full_request_recorded_beside_an_earlier_request_s_classes_resets_every_wait() -> None:
    """A build that knows no classes clears only the stamp of the retry request it served;
    its next full request is a plain one."""
    stale = {"file_waits": WAITS, **_retrying("dependency"), "requested_at": "t1"}
    turn = source_sync.TurnResult()
    source_sync.start_waits(turn, stale)
    assert turn.waits == {}
    assert app.request_over(stale, full=False, retry=["item"]) is None
