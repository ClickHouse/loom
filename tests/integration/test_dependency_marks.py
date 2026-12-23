"""The called code that changed, end to end against a live ClickHouse: a real repository is
indexed commit by commit, and the link pass records on each memory's link the functions its
code calls that changed since it was written, through the edges the index holds. memory.get
and the lessons of code.symbol say so.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic_core import to_jsonable_python

from tests.integration import test_memory_code_links as links
from tests.integration.test_memory_code_links import _index, _pass, _registry_kept, _remember, env

__all__ = ["_registry_kept", "env"]
pytestmark = pytest.mark.asyncio

RULES, USE = "src/rules.py", "src/billing.py"
LIMIT = "def price_limit(n):\n    return n > 1\n"
BILLING = """from src.rules import price_limit


def apply_price(n):
    return price_limit(n)


class Invoice:
    def total(self, n):
        return price_limit(n) + 1
"""


async def _link(memory_id: str) -> Any:
    """The one link of a memory, as stored."""
    from server.memory.store import code_links as store

    (link,) = await store.for_memories(links.ORG, [memory_id])
    return link


async def _marks(memory_id: str) -> list[tuple[str, str, str]]:
    """The (path, name, commit) of the changed callees of a memory's one link."""
    link = await _link(memory_id)
    return [(m["path"], m["name"], m["commit"]) for m in link["deps_changed"]]


async def test_a_function_that_changed_is_recorded_on_the_memories_of_its_callers(env) -> None:
    c1 = env.commit({RULES: LIMIT, USE: BILLING})
    await _index(links.TRUNK, env, c1, [RULES, USE])
    caller = await _remember(links.MEM, "apply", "`apply_price` takes any price over one")
    owner = await _remember(links.MEM, "limit", "`price_limit` is where the price is cut")
    await _pass()
    assert [(await _link(m))["deps_checked_commit"] for m in (caller, owner)] == [c1, c1]

    # the signature changes with the body, and only the changed file is indexed again: the
    # caller's edge still names the function by the id it had
    c2 = env.commit({RULES: LIMIT.replace("(n)", "(n, most=2)").replace("> 1", "> most")})
    await _index(links.TRUNK, env, c2, [RULES])
    # a class calls what its methods call; its link is first computed after the change
    late = await _remember(links.MEM, "invoice", "`Invoice` adds one to the price it is given")
    result = await _pass()
    name = (await _link(owner))["qualified_name"]
    assert await _marks(caller) == [(RULES, name, c2)]
    assert (await _marks(owner), await _marks(late)) == ([], [])
    assert (result.deps_marked, (await _link(caller))["state"]) == (1, "fresh")

    c3 = env.commit({RULES: f"# prices\n{LIMIT}"})
    await _index(links.TRUNK, env, c3, [RULES])
    result = await _pass()
    # back to what `apply_price` was described with, and away from what `Invoice` was
    assert (await _marks(caller), await _marks(late)) == ([], [(RULES, name, c3)])
    assert (result.deps_marked, result.deps_cleared) == (1, 1)


async def test_links_no_pass_computed_are_computed_from_where_they_were_written(
    env, monkeypatch
) -> None:
    from server.code.store.index import symbols
    from server.memory.app import code_link_deps
    from server.memory.store import code_links as store

    monkeypatch.setattr(symbols, "IDS_PAGE", 2)  # the ids of a file are read whole all the same
    c1 = env.commit({RULES: LIMIT, USE: BILLING})
    await _index(links.TRUNK, env, c1, [RULES, USE])
    ids = [
        await _remember(links.MEM, "apply", "`apply_price` takes any price over one"),
        await _remember(links.MEM, "invoice", "`Invoice` adds one to the price it is given"),
        await _remember(links.MEM, "limit", "`price_limit` is where the price is cut"),
    ]
    await _pass()
    # what a build without the columns leaves of a link it writes
    await store.write_deps([(await _link(m), [], 0) for m in ids], "")
    c2 = env.commit({RULES: LIMIT.replace("> 1", "> 2")})
    await _index(links.TRUNK, env, c2, [RULES])
    monkeypatch.setattr(code_link_deps, "BACKFILL", 1)
    await _pass()  # the two links in src/billing.py: a page ends with a file
    assert [len(await _marks(m)) for m in ids] == [1, 1, 0]
    assert (await _link(ids[2]))["deps_checked_commit"] == ""
    await _pass()
    await _pass()
    assert [(await _link(m))["deps_checked_commit"] for m in ids] == [c2, c2, c2]
    assert [[c for _, _, c in await _marks(m)] for m in ids] == [[c2], [c2], []]


async def test_a_link_found_again_records_what_changed_while_its_code_was_gone(env) -> None:
    c1 = env.commit({RULES: LIMIT, USE: BILLING})
    await _index(links.TRUNK, env, c1, [RULES, USE])
    memory = await _remember(links.MEM, "apply", "`apply_price` takes any price over one")
    await _pass()
    await _index(links.TRUNK, env, env.commit({USE: None}), [USE])
    await _pass()
    assert (await _link(memory))["state"] == "missing"
    c3 = env.commit({RULES: LIMIT.replace("> 1", "> 2")})
    await _index(links.TRUNK, env, c3, [RULES])
    await _pass()
    await _index(links.TRUNK, env, env.commit({USE: BILLING}), [USE])
    await _pass()
    assert (await _link(memory))["state"] == "fresh"
    assert [c for _, _, c in await _marks(memory)] == [c3]


async def test_what_many_definitions_outside_tests_use_is_not_recorded(env, monkeypatch) -> None:
    from server.core.ch import get_client
    from server.memory.store import code_links as store
    from server.settings import settings

    monkeypatch.setattr(settings, "code_symbol_uses_hub_fan_in", 3)
    most, cart, tests = "src/most.ts", "src/cart.ts", "tests/test_rules.py"
    constant = "export const MOST = 2;\n"
    reads = "".join(
        f"\nexport function cart{i}(n: number) {{\n  return Math.min(n, MOST);\n}}\n"
        for i in range(3)
    )
    calls = "".join(f"\n\ndef test_{i}():\n    assert price_limit({i})\n" for i in range(3))
    files: dict[str, str | None] = {
        RULES: LIMIT,
        USE: BILLING,
        most: constant,
        cart: f'import {{ MOST }} from "./most";\n{reads}',
        tests: f"from src.rules import price_limit\n{calls}",
    }
    c1 = env.commit(files)
    await _index(links.TRUNK, env, c1, list(files))
    called = await _remember(links.MEM, "apply", "`apply_price` takes any price over one")
    read = await _remember(links.MEM, "cart", "`cart0` takes a full cart")
    await _pass()
    c2 = env.commit({RULES: LIMIT.replace("> 1", "> 2"), most: constant.replace("= 2", "= 3")})
    await _index(links.TRUNK, env, c2, [RULES, most])
    result = await _pass()
    # two functions and three tests call `price_limit`; three functions read `MOST`
    assert [c for _, _, c in await _marks(called)] == [c2]
    assert (await _marks(read), result.deps_marked, result.deps_hubs) == ([], 1, 1)

    # nor on a link computed whole, whose edge the compiler tier names by an id of its own
    # that no use is counted under
    scope = {"org": links.ORG, "ns": links.TRUNK}
    mine = "org = {org:String} AND namespace = {ns:String}"
    for table, column in (("code_edges", "to_symbol_id"), ("code_symbols", "symbol_id")):
        await get_client().execute(
            f"INSERT INTO loom.{table} SELECT * REPLACE ('scip' AS tier, 'compiler' AS {column}) "
            f"FROM (SELECT * FROM loom.{table} FINAL WHERE {mine} AND {column} IN "
            f"(SELECT symbol_id FROM loom.code_symbols WHERE {mine} AND name = 'MOST'))",
            params=scope,
        )
    (named,) = await get_client().query_all(
        f"SELECT count() AS n FROM loom.code_edges WHERE {mine} AND to_symbol_id = 'compiler'",
        scope,
    )
    assert named["n"] >= 3
    await store.write_deps([(await _link(read), [], 0)], "")
    c3 = env.commit({RULES: f"# prices\n{LIMIT}"})
    await _index(links.TRUNK, env, c3, [RULES])
    await _pass()
    assert (await _marks(read), (await _link(read))["deps_checked_commit"]) == ([], c3)


async def test_a_text_revised_after_a_rename_keeps_the_changed_callees(env) -> None:
    from server.code.domain.index.repos import configured_repos, set_registry_repos

    # the pass revises a text of the code namespace of a repository indexed on one branch
    trunk = [c for c in configured_repos() if c.namespace == links.TRUNK]
    set_registry_repos(trunk, frozenset())
    c1 = env.commit({RULES: LIMIT, USE: BILLING})
    await _index(links.TRUNK, env, c1, [RULES, USE])
    memory = await _remember(links.TRUNK, "apply", "`apply_price` takes any price over one")
    await _pass()
    c2 = env.commit({RULES: LIMIT.replace("> 1", "> 2")})
    await _index(links.TRUNK, env, c2, [RULES])
    await _pass()
    marked = await _marks(memory)
    assert [c for _, _, c in marked] == [c2]
    c3 = env.commit({USE: BILLING.replace("apply_price", "charge_price")})
    await _index(links.TRUNK, env, c3, [USE])
    assert (await _pass()).renamed == 1
    link = await _link(memory)
    assert (link["anchored_commit"], link["deps_checked_commit"]) == (c3, c2)
    assert await _marks(memory) == marked


async def _get(key: str) -> dict[str, Any]:
    """What memory.get says of the changed dependencies of the memory `key`."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get

    out = await handle_memory_get(
        MemoryGetInput(org=links.ORG, namespace=links.MEM, agent="claude-code", memory_key=key)
    )
    return _said(out)


def _said(answer: Any) -> dict[str, Any]:
    """The fields of changed dependencies of an answer or a lesson, as they are sent."""
    sent = to_jsonable_python(answer)
    return {k: v for k, v in sent.items() if k.startswith("dependencies_")}


async def test_a_memory_and_its_lesson_name_the_changed_function_its_code_calls(env) -> None:
    c1 = env.commit({RULES: LIMIT, USE: BILLING})
    for ns in (links.TRUNK, links.BRANCH):
        await _index(ns, env, c1, [RULES, USE])
    await _remember(links.MEM, "apply", "`apply_price` takes any price over one")
    await _pass()
    (lesson,) = await links._lessons(links.TRUNK, "apply_price")
    assert (await _get("apply"), _said(lesson)) == ({}, {})

    c2 = env.commit({RULES: LIMIT.replace("> 1", "> 2")})
    await _index(links.TRUNK, env, c2, [RULES])
    await _pass()
    said = await _get("apply")
    (lesson,) = await links._lessons(links.TRUNK, "apply_price")
    assert (_said(lesson), lesson["code_state"]) == (said, "fresh")
    assert said["dependencies_changed"] == [
        {"path": RULES, "symbol": "src.rules::price_limit", "changed_since": c2}
    ]
    assert f"`price_limit` in `{RULES}`, commit {c2[:7]}" in said["dependencies_note"]
    # the marks are of trunk: a lesson of another branch leaves them out
    (lesson,) = await links._lessons(links.BRANCH, "apply_price")
    assert _said(lesson) == {}

    # once the linked code itself changed, that mark stands alone
    c3 = env.commit({USE: BILLING.replace("price_limit(n)\n\n", "not price_limit(n)\n\n")})
    await _index(links.TRUNK, env, c3, [USE])
    await _pass()
    (lesson,) = await links._lessons(links.TRUNK, "apply_price")
    assert (await _get("apply"), _said(lesson), lesson["code_state"]) == ({}, {}, "changed")
