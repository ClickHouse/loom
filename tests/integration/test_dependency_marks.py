"""The called code that changed, end to end against a live ClickHouse: a real repository is
indexed commit by commit, and the link pass records on each memory's link the functions its
code calls that changed since it was written, through the edges the index holds.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

from typing import Any

import pytest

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
    from server.memory.app import code_link_deps
    from server.memory.store import code_links as store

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


async def test_a_function_called_from_more_places_than_the_limit_is_not_recorded(
    env, monkeypatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_symbol_uses_hub_fan_in", 1)
    c1 = env.commit({RULES: LIMIT, USE: BILLING})
    await _index(links.TRUNK, env, c1, [RULES, USE])
    memory = await _remember(links.MEM, "apply", "`apply_price` takes any price over one")
    await _pass()
    c2 = env.commit({RULES: LIMIT.replace("> 1", "> 2")})
    await _index(links.TRUNK, env, c2, [RULES])
    result = await _pass()
    assert (await _marks(memory), result.deps_marked, result.deps_hubs) == ([], 0, 1)
