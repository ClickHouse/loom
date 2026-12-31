"""Saying a memory is still true (memory.verify) clears its code marks in every read, under
both storage authorities: the marks stay cleared through later link passes until the code
changes again, and then every read names the later commit. A decision's marks come back once
nobody stands behind it. An agent's "still true" clears a merged pull request's mark and a
changed upstream memory's, and leaves the person's attestation as it was. Against a git
repository indexed in a live ClickHouse; the Postgres case takes a database of its own."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from server.core import pg
from server.memory.api.models_crud import MemoryVerifyInput, MemoryVerifyOutput
from tests.integration import test_event_staleness as events
from tests.integration import test_memory_code_links as linked
from tests.integration import test_memory_code_links_pg as linked_pg
from tests.integration import test_upstream_notes as upstream
from tests.integration._eventually import eventually
from tests.integration._indexed_repo import Repo, index_commit
from tests.integration.test_event_staleness import env as event_env  # noqa: F401
from tests.integration.test_memory_code_links import _registry_kept, env  # noqa: F401
from tests.integration.test_memory_code_links_pg import world  # noqa: F401
from tests.integration.test_upstream_notes import ns as upstream_ns  # noqa: F401

pytestmark = pytest.mark.asyncio

_EDITED, _GONE = "src/edited.py", "src/gone.py"
_KEY, _LOST = "edited-note", "gone-note"
_TEXTS = {
    _KEY: ("`edited_rows` returns the next number", _EDITED),
    _LOST: ("`gone_rows` multiplies by seven", _GONE),
}


def _edited(n: int) -> str:
    return f"def edited_rows(n):\n    return n + {n}\n"


# The reads that name the commit that changed the code, and those that show its state only.
_DATED = ("get", "get_by_id", "bulk_get", "list", "list by score", "search", "stale_links")
_UNDATED = ("for_file", "file lesson", "symbol lesson", "stack")


@dataclass
class _Linked:
    """Two memories of `namespace` linked to code of `repo`. `follow` runs a link pass;
    `publish` sends a write to ClickHouse, where the authority leaves that to a worker."""

    org: str
    namespace: str
    agent: str
    code: str
    repo: Repo
    follow: Callable[[], Awaitable[Any]]
    publish: Callable[[], Awaitable[Any]]

    async def commit(self, files: dict[str, str | None]) -> str:
        sha = self.repo.commit(dict(files))
        await index_commit(self.org, self.code, self.repo, sha, list(files))
        await self.follow()
        return sha


def _all(state: str, commit: str) -> dict[str, tuple[str, str] | str]:
    """What `_shown` answers when every read says `state`, since `commit`."""
    return dict.fromkeys(_DATED, (state, commit)) | dict.fromkeys(_UNDATED, state)


async def _shown(w: _Linked) -> dict[str, tuple[str, str] | str | None]:
    """The code state each read shows of the first memory; None in a read that leaves it
    out."""
    from server.memory.api.models_bulk import MemoryBulkGetInput
    from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput, MemoryListInput
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import code_plane_reads, handlers, path_lessons, query
    from server.memory.app.code_link_reads import stale_links
    from server.memory.app.for_file import handle_memory_for_file
    from server.memory.app.search.handler import handle_memory_search
    from server.memory.app.stack import handle_memory_stack

    at: dict[str, Any] = {"org": w.org, "namespace": w.namespace}
    who = at | {"agent": w.agent}
    key = _KEY
    text, path = _TEXTS[key]
    got = await handlers.handle_memory_get(MemoryGetInput(**who, memory_key=key))
    by_id = MemoryGetByIdInput(org=w.org, memory_id=got.memory_id)
    one = await handlers.handle_memory_get_by_id_op(by_id)
    bulk = await query.handle_memory_bulk_get(MemoryBulkGetInput(**who, memory_keys=[key]))
    recent = await query.handle_memory_list_op(MemoryListInput(**who))
    scored = await query.handle_memory_list_op(MemoryListInput(**who, sort_by="score"))
    found = await handle_memory_search(MemorySearchInput(**at, agent="*", query=text))
    hook = await handle_memory_for_file(
        MemoryForFileInput(**at, path=path, extra_namespaces=[w.code])
    )
    lessons = await path_lessons.lessons_for_paths(
        w.org, [w.namespace], w.code, [path], token_budget=2000
    )
    symbol = await code_plane_reads.lessons_for_symbol(
        w.org,
        w.code,
        qualified_name=got.code[0].symbol,
        paths=[path],
        namespaces=[w.namespace],
    )
    stack = await handle_memory_stack(MemoryStackInput(**who))
    stale = await stale_links(w.org, w.namespace, limit=10)

    def state(entry: Any) -> tuple[str, str]:
        return entry.code_state, entry.changed_since

    def of(entries: Any, read: Callable[[Any], Any]) -> Any:
        return next((read(e) for e in entries if e.memory_key == key), None)

    def row(rows: list[dict[str, Any]]) -> Any:
        return next((r["code_state"] for r in rows if r["memory_key"] == key), None)

    return {
        "get": state(got),
        "get_by_id": state(one),
        "bulk_get": state(bulk.results[key]),
        "list": of(recent.entries, state),
        "list by score": of(scored.entries, state),
        "search": of(found.results, lambda h: (h.code_state, h.code_changed_since)),
        "for_file": of(hook.hits, lambda h: h.code_state),
        "file lesson": row(lessons.rows),
        "symbol lesson": row(symbol),
        "stack": of(stack.entries, lambda e: e.use_guidance.freshness.code),
        "stale_links": next(
            ((a["state"], a["changed_since"]) for a in stale if a["memory_key"] == key), None
        ),
    }


async def _verify(w: _Linked, memory_id: str) -> MemoryVerifyOutput:
    from server.memory.app.verify import handle_memory_verify

    out = await handle_memory_verify(
        MemoryVerifyInput(org=w.org, memory_id=memory_id, actor="process:you")
    )
    await w.publish()
    return out


async def _links(w: _Linked, key: str) -> list[tuple[str, str, bool]]:
    """memory.get's links of memory `key`: each one's state and commit, and whether its
    mark was cleared."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get

    at = MemoryGetInput(org=w.org, namespace=w.namespace, agent=w.agent, memory_key=key)
    return [(a.state, a.changed_since, a.confirmed) for a in (await handle_memory_get(at)).code]


async def _searched(w: _Linked, key: str) -> bool:
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.handler import handle_memory_search

    found = await handle_memory_search(
        MemorySearchInput(org=w.org, namespace=w.namespace, agent="*", query=_TEXTS[key][0])
    )
    return key in {h.memory_key for h in found.results}


async def _read_first(w: _Linked, commit: str) -> bool:
    """Whether a code answer that shows `edited_rows` at `commit` reads the lessons of its
    file ahead of other files'."""
    from server.memory.app import path_lessons

    paths = await path_lessons.paths_with_matched_links(
        w.org,
        [w.namespace],
        w.code,
        [_EDITED],
        {_EDITED: {"edited_rows"}},
        path_lessons.SourceSpans({}, {_EDITED: {commit}}),
        timeout_s=30.0,
    )
    return paths == {_EDITED}


async def _assert_the_marks_clear_until_the_next_change(w: _Linked, ids: dict[str, str]) -> None:
    from server.memory.store import code_links as store

    fresh = await _shown(w)
    assert fresh["get"] == fresh["search"] == ("fresh", "") and fresh["stale_links"] is None
    first = await w.commit({_EDITED: _edited(2), _GONE: None})
    assert await _shown(w) == _all("changed", first)
    assert not await _read_first(w, first)
    assert await _links(w, _LOST) == [("missing", first, False)]
    assert not await _searched(w, _LOST)

    for key, state in ((_KEY, "changed"), (_LOST, "missing")):
        said = await _verify(w, ids[key])
        assert said.marks_cleared and not said.attestation_kept
        assert await _links(w, key) == [(state, first, True)]
    assert await _shown(w) == fresh
    assert await _read_first(w, first)
    assert await _searched(w, _LOST)
    assert not (await _verify(w, ids[_KEY])).marks_cleared

    # a pass over a commit that leaves the code alone, then the policy of a link due for it
    await asyncio.sleep(1.1)
    await w.commit({"src/other.py": "def other_rows():\n    return []\n"})
    assert await _shown(w) == fresh
    (link,) = await store.for_memories(w.org, [ids[_KEY]])
    await store.insert([store.link_row(link, follows=link["version"], policy_due=1)])
    await w.follow()
    (judged,) = await store.for_memories(w.org, [ids[_KEY]])
    assert judged["version"] > link["version"] and not judged["policy_due"]
    assert await _shown(w) == fresh

    second = await w.commit({_EDITED: _edited(3)})
    assert await _shown(w) == _all("changed", second)
    assert await _links(w, _KEY) == [("changed", second, False)]
    # nobody has answered this mark: it keeps the first commit that changed the code
    await w.commit({_EDITED: _edited(4)})
    assert await _shown(w) == _all("changed", second)


async def _remember(w: _Linked) -> dict[str, str]:
    """The two memories, written before their code is indexed; the first is pinned, so that
    memory.stack serves it."""
    from server.code.domain.index.remote import repo_tag
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    ids = {}
    for key, (text, path) in _TEXTS.items():
        out = await handle_memory_set(
            MemorySetInput(
                org=w.org,
                namespace=w.namespace,
                agent=w.agent,
                memory_key=key,
                value=text,
                files=[path],
                tags=[repo_tag(linked.REMOTE)],
                pinned=key == _KEY,
                wait_for_verdict=True,
            )
        )
        ids[key] = str(out.memory_id)
    await w.publish()
    await w.commit({_EDITED: _edited(1), _GONE: "def gone_rows(n):\n    return n * 7\n"})
    return ids


@pytest.fixture
def on_clickhouse() -> None:
    """The ClickHouse authority. A run under Postgres skips the case: it would read the
    tables that deployment moved, which `_moved_tables` refuses."""
    if pg.enabled():
        pytest.skip("a case of the ClickHouse authority")


def _on_clickhouse(repo: Repo) -> _Linked:
    async def published() -> None:
        return None

    return _Linked(
        linked.ORG, linked.MEM, "claude-code", linked.TRUNK, repo, linked._pass, published
    )


@pytest.mark.usefixtures("on_clickhouse")
async def test_every_read_clears_the_marks_until_the_next_change(env: Repo) -> None:  # noqa: F811
    w = _on_clickhouse(env)
    await _assert_the_marks_clear_until_the_next_change(w, await _remember(w))


async def test_every_read_clears_the_marks_under_postgres(
    world: linked_pg.World,  # noqa: F811
) -> None:
    from server.memory.app import code_link_recheck
    from server.memory.app.pg_delivery import deliver_namespace

    org = world.orgs[0]

    async def published() -> bool:
        await deliver_namespace(org, linked_pg.MEM)
        return not await world.pool.fetchval(
            "SELECT count(*) FROM loom.memory_deliveries WHERE org = $1 AND NOT settled", org
        )

    async def publish() -> None:
        await eventually(published, description="the memories' rows published")

    async def follow() -> None:
        await code_link_recheck.recheck_all(await linked_pg._pass(world))

    w = _Linked(org, linked_pg.MEM, "a", world.code[org], world.repo, follow, publish)
    await _assert_the_marks_clear_until_the_next_change(w, await _remember(w))


@contextmanager
def _signed_in(
    org: str, subject: str, transport: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.observability import invocation
    from server.operations.base import Role

    caller = AuthInfo(
        subject=subject,
        org=org,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    with monkeypatch.context() as patch:
        patch.setattr(invocation, "call_transport", lambda: transport)
        set_current_auth(caller)
        try:
            yield
        finally:
            set_current_auth(None)


async def _kept_by_an_agent(org: str, namespace: str, key: str, patch: pytest.MonkeyPatch) -> None:
    """An agent passes on that memory `key`, which a person attested, is still true."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get
    from server.memory.app.verify import handle_memory_verify

    at = {"org": org, "namespace": namespace, "agent": "claude-code", "memory_key": key}
    before = await handle_memory_get(MemoryGetInput(**at))
    assert before.verified_by == "human:ana"
    with _signed_in(org, "ana", "mcp", patch):
        out = await handle_memory_verify(MemoryVerifyInput(**at))
    after = await handle_memory_get(MemoryGetInput(**at))
    assert out.attestation_kept and out.version == after.version > before.version
    assert (after.verified_by, after.verified_at) == (before.verified_by, before.verified_at)


async def _attested_by_ana(org: str, namespace: str, key: str, patch: pytest.MonkeyPatch) -> str:
    """Ana's own call says that memory `key` is still true; its memory_id."""
    from server.memory.app.verify import handle_memory_verify

    at = {"org": org, "namespace": namespace, "agent": "claude-code", "memory_key": key}
    with _signed_in(org, "ana", "http", patch):
        out = await handle_memory_verify(MemoryVerifyInput(**at))
    assert out.verification == "human" and not out.attestation_kept
    return out.memory_id


@pytest.mark.usefixtures("on_clickhouse")
async def test_a_withdrawn_confirmation_brings_a_decisions_marks_back(
    env: Repo,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.domain.index.remote import repo_tag
    from server.memory.api.models_decision import DecisionRecordInput, DecisionReviewInput
    from server.memory.app import decision_review
    from server.memory.app.decision import handle_decision_record

    # reviews wait until every live replica records them; this test needs no server
    monkeypatch.setattr(decision_review, "_ready_until", float("inf"))
    w = _on_clickhouse(env)
    text, path = _TEXTS[_KEY]
    at: dict[str, Any] = {"org": w.org, "namespace": w.namespace}
    decision = await handle_decision_record(
        DecisionRecordInput(
            **at,
            agent=w.agent,
            category="rows",
            scenario="what the row counter returns",
            reasoning="Callers count from one.",
            outcome=text,
            files=[path],
            tags=[repo_tag(linked.REMOTE)],
        )
    )
    key = decision.memory_key
    await w.commit({_EDITED: _edited(1)})
    first = await w.commit({_EDITED: _edited(2)})
    assert await _links(w, key) == [("changed", first, False)]
    memory_id = await _attested_by_ana(w.org, w.namespace, key, monkeypatch)
    assert await _links(w, key) == [("changed", first, True)]
    with _signed_in(w.org, "ana", "http", monkeypatch):
        await decision_review.handle_decision_review(
            DecisionReviewInput(**at, memory_id=memory_id, action="withdraw")
        )
    assert await _links(w, key) == [("changed", first, False)]


@pytest.mark.usefixtures("on_clickhouse")
async def test_an_agents_still_true_clears_the_mark_of_a_merged_pull_request(
    event_env: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace, key = event_env["mem"], "auth-status"
    await events._remember(namespace, key, "Auth refactor in progress, waiting on PR #4127.")
    await events._pass(event_env["start"])
    await _attested_by_ana(events.ORG, namespace, key, monkeypatch)
    await asyncio.sleep(1.1)
    await events._item(event_env["trunk"], 4127, closed=True, is_pr=True)
    assert (await events._out_of_date(namespace, key))["validate"] == [key]
    await _kept_by_an_agent(events.ORG, namespace, key, monkeypatch)
    assert await events._out_of_date(namespace, key) == {
        "events": [("#4127", "merged", False)],
        "validate": [],
        "health": 0,
    }


@pytest.mark.usefixtures("on_clickhouse")
async def test_an_agents_still_true_settles_a_changed_upstream_memory(
    upstream_ns: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace, key = upstream_ns, upstream.DECISION
    await upstream._rested(namespace)
    await _attested_by_ana(upstream.ORG, namespace, key, monkeypatch)
    await asyncio.sleep(1.1)
    await upstream._set(namespace, upstream.ASSUMPTION, "Billing moved to advisory locks.")
    assert "upstream_changes" in await upstream._get(namespace)
    await _kept_by_an_agent(upstream.ORG, namespace, key, monkeypatch)
    assert "upstream_changes" not in await upstream._get(namespace)
