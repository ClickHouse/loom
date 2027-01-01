"""memory.list in both orders, memory.bulk_get and memory.get_by_id serve the code state
memory.get does, for a memory in each state, under both storage authorities, with one read
of the code links for a page (`server.memory.app.code_state`). Against a git repository
indexed in a live ClickHouse; the Postgres case takes a database of its own."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.core import pg
from server.core.ch import query_tag
from server.memory.api.models_bulk import MemoryBulkGetInput
from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput, MemoryListInput
from tests.integration import test_memory_code_links as linked
from tests.integration import test_memory_code_links_pg as linked_pg
from tests.integration._indexed_repo import Repo, index_commit
from tests.integration._op_timing import count, statements_by_call
from tests.integration.test_memory_code_links import _registry_kept, env  # noqa: F401
from tests.integration.test_memory_code_links_pg import world  # noqa: F401

pytestmark = pytest.mark.asyncio

_KEEP = "def keep():\n    return 0\n"
_BEFORE = {
    "src/kept.py": "def kept_rows(n):\n    return list(range(n))\n",
    "src/old_home.py": "def carried_rows(n):\n    return [n] * n\n",
    "src/edited.py": "def edited_rows(n):\n    return n + 1\n",
    "src/replaced.py": _KEEP + "\n\ndef lost_rows(data):\n    return sorted(data)[:10]\n",
    "src/gone.py": "def gone_rows(n):\n    return n * 7\n",
}
_AFTER = {
    "src/edited.py": "def edited_rows(n):\n    return n + 2\n",
    "src/replaced.py": _KEEP + "\n\ndef warm_up(host):\n    connect(host).ping()\n",
    "src/gone.py": None,
}
# The state each memory ends in, by its key: its text and the files it names, which a read
# selects to tell a link made from it. `plain` names no code.
_TEXTS: dict[str, tuple[str, list[str]]] = {
    "fresh": ("`kept_rows` lists the first n", ["src/kept.py"]),
    "moved": ("`carried_rows` repeats n", ["src/old_home.py"]),
    "changed": ("`edited_rows` adds one", ["src/edited.py"]),
    "unresolved": ("`lost_rows` keeps the first ten", ["src/replaced.py"]),
    "missing": ("`gone_rows` multiplies by seven", ["src/gone.py"]),
    "plain": ("the users were happy with the result", []),
}
_WANT = {"fresh": False, "moved": False, "changed": True, "unresolved": True, "missing": True}
_KEYS = [*_TEXTS, "untagged"]  # `untagged` names a function, and no repository


async def _through_a_change(
    org: str, code: str, repo: Repo, link: Callable[[], Awaitable[Any]]
) -> str:
    """Link the memories to the code of one commit, then follow it to the next, whose sha
    is returned."""
    await index_commit(org, code, repo, repo.commit(dict(_BEFORE)), list(_BEFORE))
    await link()
    after = repo.commit(dict(_AFTER), mv=("src/old_home.py", "src/new_home.py"))
    await index_commit(org, code, repo, after, [*_AFTER, "src/old_home.py", "src/new_home.py"])
    await link()
    return after


def _coded(entry: Any) -> tuple[str, str]:
    dumped = entry.model_dump(mode="json")
    assert ("code_state" in dumped) == bool(entry.code_state)
    return entry.code_state, entry.changed_since


async def _assert_the_reads_agree(
    ch_client: Any, org: str, namespace: str, agent: str, after: str
) -> None:
    """Each read of the memories says what memory.get says of each, with one read of the
    links for a page and none for a count, a poll or a page that names no repository."""
    from server.memory.app import handlers, query

    who = {"org": org, "namespace": namespace, "agent": agent}
    link_reads: dict[str, int] = {}

    async def tagged(name: str, call: Awaitable[Any]) -> Any:
        rid = uuid.uuid4().hex
        with query_tag(f"code-state {rid}"):
            out = await call
        ran = statements_by_call(ch_client, "code-state", [rid])[rid]
        link_reads[name] = count(ran, "Select", "loom.memory_code_links")
        return out

    def listed(**over: Any) -> Awaitable[Any]:
        return query.handle_memory_list_op(MemoryListInput(**who, **over))

    got = {
        key: await handlers.handle_memory_get(MemoryGetInput(**who, memory_key=key))
        for key in _KEYS
    }
    want = {key: _coded(out) for key, out in got.items()}
    assert want == {
        **{state: (state, after if dated else "") for state, dated in _WANT.items()},
        "plain": ("", ""),
        "untagged": ("", ""),
    }

    recent = await tagged("list", listed())
    assert {e.memory_key: _coded(e) for e in recent.entries} == want
    scored = await tagged("score", listed(sort_by="score", fields=["value"]))
    assert {e.memory_key: _coded(e) for e in scored.entries} == want
    bulk = await tagged(
        "bulk_get",
        query.handle_memory_bulk_get(MemoryBulkGetInput(**who, memory_keys=_KEYS)),
    )
    assert {key: _coded(out) for key, out in bulk.results.items()} == want
    assert {key: out.code for key, out in bulk.results.items()} == {
        key: out.code for key, out in got.items()
    }
    for key, out in got.items():
        by_id = MemoryGetByIdInput(org=org, memory_id=out.memory_id)
        one = await tagged(key, handlers.handle_memory_get_by_id_op(by_id))
        assert _coded(one) == want[key], key
    unlinkable = link_reads.pop("untagged")
    assert set(link_reads.values()) == {1}, link_reads

    link_reads.clear()
    await tagged("count_only", listed(count_only=True))
    await tagged("count_only by score", listed(count_only=True, sort_by="score"))
    polled = await tagged("poll", listed(known_version=recent.namespace_version))
    page = await tagged("page", listed(prefix="untagged"))
    assert polled.unchanged and [e.memory_key for e in page.entries] == ["untagged"]
    assert {unlinkable, *link_reads.values()} == {0}, link_reads


async def test_every_read_says_each_state_memory_get_does(
    env: Repo,  # noqa: F811
    ch_client: Any,
) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    if pg.enabled():
        # It would read the tables that deployment moved, which `_moved_tables` refuses.
        pytest.skip("a case of the ClickHouse authority")
    for key, (text, files) in _TEXTS.items():
        await linked._remember(linked.MEM, key, text, files=files)
    after = await _through_a_change(linked.ORG, linked.TRUNK, env, linked._pass)
    who = {"org": linked.ORG, "namespace": linked.MEM, "agent": "claude-code"}
    await handle_memory_set(MemorySetInput(**who, memory_key="untagged", value="`kept_rows`"))
    await _assert_the_reads_agree(ch_client, linked.ORG, linked.MEM, "claude-code", after)


async def test_every_read_says_each_state_memory_get_does_under_postgres(
    world: linked_pg.World,  # noqa: F811
    ch_client: Any,
) -> None:
    from server.memory.app import code_link_recheck

    org = world.orgs[0]

    async def link() -> None:
        await code_link_recheck.recheck_all(await linked_pg._pass(world))

    for n, (key, (text, files)) in enumerate(_TEXTS.items(), 1):
        await linked_pg._commit(
            world, org, str(uuid.uuid4()), text, version=n, memory_key=key, files=files
        )
    after = await _through_a_change(org, world.code[org], world.repo, link)
    untagged = {"memory_key": "untagged", "tags": [], "files": []}
    await linked_pg._commit(world, org, str(uuid.uuid4()), "`kept_rows`", version=9, **untagged)
    await _assert_the_reads_agree(ch_client, org, linked_pg.MEM, "a", after)
