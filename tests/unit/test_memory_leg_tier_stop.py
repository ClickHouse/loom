"""The memory leg of `search.query` and of `memory.search` names the namespaces the vector
search of the question ended before.

A scoped token's search reads its namespaces in the token's priority order: it runs the
question's vector search one namespace at a time and ends it at the first whose best match
reaches `memory_search_tier_stop_similarity`. Its memory leg then reads `partial` with
reason `tier_stop` and names the readable namespaces after that one; a namespace limit
that also left names out keeps its own reason, and its names come first. A request that
names its namespaces reads every name, so its memory leg reads `searched`. The real
`memory.search` runs under each case, with its vector reads stood in.
"""

from __future__ import annotations

import copy
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

import server.auth.context as auth_context
import server.identity.app.namespace_visibility as namespace_visibility
from server.auth.context import set_current_auth
from server.core import grant_cache
from server.core.read_envelope import REASON_WORDS, UNREAD_REASONS, Coverage, finish_coverage
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.app import retrieval, search_pages
from server.memory.app.loom_search import fanout
from server.memory.app.loom_search import plan as loom_plan
from server.memory.app.search import handler
from server.memory.domain.search_types import SearchHit
from server.observability.event_args import coverage_columns
from server.settings import settings
from server.transport import mcp_tools
from tests.unit._memory_search_pkg import patch_handler_name
from tests.unit._search_pages_fakes import PageStore
from tests.unit._search_plan import NO_DEADLINE, search_plan
from tests.unit.memory_search_fakes import install_search_fakes
from tests.unit.test_mcp_lean_results import PAYLOAD as SEARCH_PAYLOAD
from tests.unit.test_memory_search_parallel_legs import _scoped_auth

ORG = "o"
# A scoped token's namespaces in its priority order, each with its role.
TOKEN = {"kb": "admin", "shared": "viewer", "team": "viewer"}
SCOPE = list(TOKEN)
# Either side of the default stop, 0.40.
CLOSE, MIDDLING = 0.55, 0.30


def _hit(key: str, sim: float) -> SearchHit:
    return SearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"fact about {key}",
        distance=1.0 - sim,
        rank_score=sim,
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """One real memory.search under each search. A request that names its namespaces
    reads every name of `SCOPE` and no other."""
    state = install_search_fakes(monkeypatch)

    async def readable_named(org: str, namespace: str, names: list[str]) -> Any:
        return [n for n in names if n in SCOPE], len([n for n in names if n not in SCOPE])

    monkeypatch.setattr(loom_plan, "readable_named", readable_named)
    return state


async def _sections(**fields: Any) -> tuple[dict[str, Any], Coverage]:
    """The memory section and the coverage of a `search.query` addressed to `kb`."""
    plan = await search_plan(
        org=ORG, namespace="kb", query="retry budget", sections=["memory"], **fields
    )
    payload, cov = await fanout.search_sections(plan, NO_DEADLINE)
    return payload["memory"], cov


async def _token_search(**roles: str) -> tuple[dict[str, Any], Coverage]:
    """The memory section and the coverage of a `search.query` under a scoped token whose
    namespaces, in its order, are those of `roles` (`TOKEN` when none is given)."""
    set_current_auth(_scoped_auth(ORG, **(roles or TOKEN)))
    try:
        return await _sections()
    finally:
        set_current_auth(None)


def _leg(cov: Coverage) -> tuple[str, str | None, list[str] | None]:
    (leg,) = cov.legs
    return leg.state, leg.reason, leg.namespaces


def _vector_reads(env: SimpleNamespace) -> list[str]:
    """The namespaces the question's vector search read, in order, each once."""
    return list(dict.fromkeys(q.namespace for q in env.search_queries))


async def test_a_scoped_tokens_search_names_the_namespaces_its_vector_search_ended_before(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a scoped token's search whose first namespace holds a close match
    answers a memory leg that reads searched, names a namespace the token lists and
    cannot read, or drops a namespace of the scope from `namespaces_searched`."""

    async def grants(org: str, subject: str) -> grant_cache.GrantMap:
        # The grant of the token's subject on `restricted` is revoked, which caps the
        # token's claim there at nothing (`authz.claim_cap`).
        return grant_cache.GrantMap(ranks={"restricted": 0})

    monkeypatch.setattr(grant_cache, "grant_map", grants)
    env.hits_by_ns["kb"] = [_hit("budget", CLOSE)]
    env.hits_by_ns["shared"] = [_hit("better", 0.9)]
    memory, cov = await _token_search(
        kb="admin", restricted="viewer", shared="viewer", team="viewer"
    )
    assert _vector_reads(env) == ["kb"]
    assert _leg(cov) == ("partial", "tier_stop", ["shared", "team"])
    assert memory["namespaces_searched"] == SCOPE and memory["namespaces_skipped"] == []
    assert "tier_stop" in UNREAD_REASONS
    finished = finish_coverage(cov, empty=False, view="full")
    assert not finished.complete
    assert f"Partly searched: memory ({REASON_WORDS['tier_stop']})." in finished.summary
    assert "restricted" not in finished.model_dump_json()


async def test_a_match_under_the_stop_ends_no_vector_search(env: SimpleNamespace) -> None:
    """Fails when a match under the stop ends the vector search, or a search that read
    every namespace of the token answers a memory leg that is not searched."""
    env.hits_by_ns["kb"] = [_hit("budget", MIDDLING)]
    _, cov = await _token_search()
    assert _vector_reads(env) == SCOPE
    assert _leg(cov) == ("searched", None, None)
    assert finish_coverage(cov, empty=False, view="full").complete


@pytest.mark.parametrize("scoped", [False, True])
async def test_a_named_search_reads_every_name_past_a_close_match(
    env: SimpleNamespace, scoped: bool
) -> None:
    """A request that names its namespaces asks for each of them, whoever sends it. Fails
    when a close match in its first name ends the vector search before a later name, under
    a scoped token's order too, or the memory leg of a search that read every name is not
    searched."""
    env.hits_by_ns["kb"] = [_hit("budget", CLOSE)]
    env.hits_by_ns["shared"] = [_hit("better", 0.9)]
    set_current_auth(_scoped_auth(ORG, **TOKEN) if scoped else None)
    try:
        memory, cov = await _sections(namespaces=SCOPE)
    finally:
        set_current_auth(None)
    assert sorted(_vector_reads(env)) == SCOPE
    assert _leg(cov) == ("searched", None, None)
    assert memory["namespaces_searched"] == SCOPE and memory["namespaces_skipped"] == []
    assert finish_coverage(cov, empty=False, view="full").complete


async def test_a_namespace_limit_keeps_its_reason_and_names_both_groups(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the names the vector search ended before replace the reason of a limit
    that left names out, which a caller can change, or are left off its leg, or a name
    is listed twice."""
    monkeypatch.setattr(settings, "memory_search_fanout_max_namespaces", 1)
    env.hits_by_ns["kb"] = [_hit("budget", CLOSE)]
    memory, cov = await _token_search()
    assert _vector_reads(env) == ["kb"]
    assert memory["namespaces_skipped"] == ["team"]
    assert _leg(cov) == ("partial", "fanout_limit", ["team", "shared"])


async def test_a_namespace_whose_read_failed_is_not_named(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the leg names a namespace whose vector read failed open, which the
    search reached, beside the ones it ended before."""

    async def fresh_part(q: Any, *, ch: Any = None) -> list[SearchHit]:
        if q.namespace == "kb":
            raise RuntimeError("Code: 10. Not found column org: in block k String(size = 0)")
        return [_hit("budget", CLOSE)] if q.namespace == "shared" else []

    monkeypatch.setattr(retrieval, "vector_search", fresh_part)
    _, cov = await _token_search()
    assert _leg(cov) == ("partial", "tier_stop", ["team"])


async def _memory_search(**asked: Any) -> MemorySearchOutput:
    return await handler.handle_memory_search_op(
        MemorySearchInput(org=ORG, agent="a", query="retry budget", auto_touch=False, **asked)
    )


async def test_memory_search_names_the_namespaces_its_vector_search_ended_before(
    env: SimpleNamespace,
) -> None:
    """Fails when a scoped token's `all_mine` search that ended at its first namespace
    answers a coverage whose memory leg reads searched."""
    env.hits_by_ns["priv"] = [_hit("budget", CLOSE)]
    set_current_auth(_scoped_auth(ORG, priv="admin", pub="viewer"))
    try:
        out = await _memory_search(namespace="priv", namespace_scope="all_mine", coverage="full")
    finally:
        set_current_auth(None)
    assert _vector_reads(env) == ["priv"]
    assert out.coverage is not None
    assert _leg(out.coverage) == ("partial", "tier_stop", ["pub"])
    assert not out.coverage.complete
    assert (out.namespaces_searched, out.namespaces_skipped) == (["priv", "pub"], [])
    assert coverage_columns(out.model_dump(mode="json")) == {
        "out_coverage_complete": "false",
        "out_coverage_legs": "memory=partial:tier_stop",
    }


@pytest.fixture
def pages(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    """A store for the pages the searches of `env` park, and a head read that finds every
    parked row as it was ranked."""
    parked = PageStore()
    patch_handler_name(monkeypatch, "get_client", lambda: parked)
    monkeypatch.setattr(search_pages, "get_client", lambda: parked)

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        return {
            k: {
                "version": 1,
                "status": "active",
                "tags": [],
                "content_sha256": k[-1],
                "memory_type": "semantic",
            }
            for k in keys
        }

    patch_handler_name(monkeypatch, "guidance_heads", heads)
    patch_handler_name(monkeypatch, "judged_heads", heads)


@pytest.mark.usefixtures("pages")
async def test_a_later_page_names_them_as_its_first_call_did(env: SimpleNamespace) -> None:
    """Fails when a page of the ranked tail, which reads no vectors, answers a memory leg
    that reads searched after a first call whose vector search ended at a tier."""
    env.hits_by_ns["priv"] = [
        dataclasses.replace(
            _hit(key, CLOSE - i / 100), version=1, identity=("a", "-", "-"), content_sha256=key
        )
        for i, key in enumerate(("a", "b", "c", "d"))
    ]
    asked = {"namespace": "priv", "namespace_scope": "all_mine", "top_k": 2}
    set_current_auth(_scoped_auth(ORG, priv="admin", pub="viewer"))
    try:
        first = await _memory_search(paging=True, **asked)
        assert first.next_page and first.coverage is not None
        later = await _memory_search(page=first.next_page, **asked)
    finally:
        set_current_auth(None)
    assert [h.memory_key for h in later.results] == ["c", "d"]
    assert later.coverage is not None
    assert _leg(later.coverage) == _leg(first.coverage) == ("partial", "tier_stop", ["pub"])


async def test_a_private_first_pass_is_no_tier_stop(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fan-out under no scoped token reads the private namespaces first and the public
    ones when that pass comes up short. Fails when its leg takes the reason of a tier
    stop."""

    async def mine(org: str, subject: str | None = None) -> list[str]:
        return ["home", "pub"]

    async def visibility(org: str, namespaces: list[str]) -> dict[str, str]:
        return {"home": "private", "pub": "public"}

    monkeypatch.setattr(auth_context, "resolve_my_namespaces", mine)
    monkeypatch.setattr(namespace_visibility, "visibility_map", visibility)
    env.hits_by_ns["home"] = [_hit("budget", 0.9)]
    out = await _memory_search(namespace="home", namespace_scope="all_mine")
    assert _vector_reads(env) == ["home"]
    assert out.coverage is not None
    assert _leg(out.coverage) == ("searched", None, None)


def _text(*legs: dict[str, Any], **listed: list[str]) -> list[str]:
    """The lines of the `loom_search` text of an answer whose coverage holds `legs` and
    whose memory section lists `listed` (`namespaces_searched`, `namespaces_skipped`)."""
    payload = copy.deepcopy(SEARCH_PAYLOAD)
    payload["memory"].update(listed)
    payload["coverage"] = {"complete": False, "summary": "", "legs": list(legs)}
    answer = mcp_tools.search_answer(payload, {"query": "q"}, "local")
    return str(answer["content"][0]["text"]).splitlines()


def test_the_loom_search_text_names_them_apart_from_the_unread_ones() -> None:
    """Fails when the text says that the namespaces the vector search ended before were
    not read, which the search's other legs may have done, or does not name them."""
    stopped = {"leg": "memory", "state": "partial", "reason": "tier_stop", "namespaces": ["b"]}
    limited = {
        "leg": "profile",
        "state": "partial",
        "reason": "fanout_limit",
        "namespaces": ["c"],
    }
    ended = (
        "The vector search of the question ended before: b; "
        "name one to search it if this answer falls short."
    )
    assert ended in _text(stopped)
    assert not [line for line in _text(stopped) if line.startswith("Not read")]
    both = _text(stopped, limited)
    assert "Not read: c; name one to search it." in both and ended in both


async def test_the_loom_search_text_splits_a_leg_that_names_both_groups(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the text says that a namespace the vector search ended before was not
    read, because the leg that names it carries the reason of a limit, or counts the
    names the summary view cut from that leg with the other group."""
    monkeypatch.setattr(settings, "memory_search_fanout_max_namespaces", 1)
    env.hits_by_ns["kb"] = [_hit("budget", CLOSE)]
    memory, cov = await _token_search()
    listed = {k: memory[k] for k in ("namespaces_searched", "namespaces_skipped")}
    assert listed == {"namespaces_searched": ["kb", "shared"], "namespaces_skipped": ["team"]}
    (leg,) = finish_coverage(cov, empty=False, view="full").model_dump(mode="json")["legs"]
    assert (leg["reason"], leg["namespaces"]) == ("fanout_limit", ["team", "shared"])
    full = _text(leg, **listed)
    assert "Not read: team; name one to search it." in full
    ended = (
        "The vector search of the question ended before: {}; "
        "name one to search it if this answer falls short."
    )
    assert ended.format("shared") in full
    # The summary view keeps a leg's first name and counts the rest: two of the limit's
    # names, then two the vector search ended before.
    wide = {"namespaces_searched": ["kb", "shared", "wiki"], "namespaces_skipped": ["team", "ops"]}
    cut = _text({**leg, "namespaces": ["team"], "namespaces_more": 3}, **wide)
    assert "Not read: team (+1 more); name one to search it." in cut
    assert ended.format("2 namespaces") in cut
    # A limit alone: the section lists every name the leg counts as one it left unread.
    alone = {"namespaces_searched": ["kb"], "namespaces_skipped": ["team", "ops", "wiki"]}
    cut = _text({**leg, "namespaces": ["team"], "namespaces_more": 2}, **alone)
    assert "Not read: team (+2 more); name one to search it." in cut
    assert not [line for line in cut if line.startswith("The vector search")]
