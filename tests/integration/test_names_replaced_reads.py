"""Every surface that serves several memories says of a note what a replaced decision was
about: `memory.search`, `loom_search` and a page it parked, `context.pack`,
`memory.for_file` and the review worklist. The mark moves no hit, one confirmation by a
person clears it everywhere, and what a private note names stays with its owner.

The real operations, gates and handlers, served in this process (`_in_process.served`). Runs
under both authorities (the `integration-postgres` job names the file). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.memory.app import names_replaced
from server.memory.app.search import pg_validation
from server.memory.domain.served_label import REPLACED_PART
from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration.test_private_notes import HOME, TEAM, _Team
from tests.integration.test_private_notes import team as team  # the fixture

STORE, NOTE = "decisions/session-store", "setup/integration-tests"
REDIS, POSTGRES = "Sessions live in Redis.", "Sessions live in Postgres."
EXPORT = "Export `REDIS_URL` before the integration tests."
QUERY = "export before the integration tests"
FILE = "tests/setup.py"
SHORT = "names `REDIS_URL`; a decision about Redis was replaced on "


@pytest.fixture(autouse=True)
def no_list_held() -> None:
    names_replaced._LISTS.clear()


async def _set(team: _Team, who: str, key: str, value: str, **more: Any) -> dict[str, Any]:
    fields = {"agent": "helper", "memory_type": "semantic", "private": False}
    out = await team.ok(who, "memory.set", memory_key=key, value=value, **fields | more)
    await team.landed(out["namespace"])
    return out


async def _listed(team: _Team, namespace: str = TEAM) -> None:
    """The namespace's list as its next refresh builds it, with every write in ClickHouse."""
    await _in_process.drain()
    await pg_validation.admit(team.org, [namespace])
    await names_replaced._refresh((team.org, namespace))


async def _replaced(team: _Team, who: str = "bob", **more: Any) -> None:
    """A decision about Redis, a note of the team that names it and the decision's new text."""
    await _set(team, who, STORE, REDIS, memory_type="decision", **more)
    await _set(team, "bob", NOTE, EXPORT, files=[FILE])
    await _set(team, who, STORE, POSTGRES, memory_type="decision", **more)
    await _listed(team, HOME if more.get("private") else TEAM)


def _said(hits: list[dict[str, Any]]) -> dict[str, str]:
    """The mark of each hit that carries one, by its key."""
    return {h["memory_key"]: h["names_replaced"][0]["text"] for h in hits if "names_replaced" in h}


async def _surfaces(team: _Team, who: str = "bob") -> dict[str, Any]:
    """What each read of the note says of a replaced decision: the marks it serves, and the
    text an agent reads."""
    search = await team.ok(who, "memory.search", query=QUERY)
    loom = await team.ok(who, "search.query", query=QUERY, namespace_scope="this")
    pack = await team.ok(who, "context.pack", agent="helper", query=QUERY)
    in_file = await team.ok(who, "memory.for_file", path=FILE)
    waiting = await team.ok(who, "namespace.worklist", kinds=["names_replaced"])
    return {
        "search": _said(search["results"] + search.get("private_results", [])),
        "loom_search": _said(loom["memory"]["results"] + loom["memory"].get("private_results", [])),
        "pack": "".join(line for line in pack["rendered"].splitlines() if SHORT in line),
        "for_file": _said(in_file["hits"]),
        "worklist": [(e["target_key"], e["replaced"]["text"]) for e in waiting["entries"]],
        "legends": [
            pack["rendered"].count(REPLACED_PART),
            in_file["rendered"].count(REPLACED_PART),
        ],
        "ranks": [(h["memory_key"], h["similarity"]) for h in search["results"]],
    }


async def test_each_surface_says_it_until_a_person_confirms_the_note(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _replaced(team)
    seen = await _surfaces(team)
    text = seen["search"].get(NOTE, "")
    assert text.startswith(SHORT) and text.endswith(f"({TEAM}/{STORE})")
    assert seen["search"] == seen["loom_search"] == seen["for_file"] == {NOTE: text}
    assert f"{text}. " in seen["pack"] and EXPORT in seen["pack"]
    assert seen["legends"] == [1, 1]
    assert seen["worklist"] == [(NOTE, text)]

    # The same hits in the same order with the same scores as where nothing is marked.
    async def none(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    with monkeypatch.context() as unmarked:
        unmarked.setattr(names_replaced, "marks", none)
        assert (await _surfaces(team))["ranks"] == seen["ranks"]

    note = await team.head(TEAM, NOTE)
    await team.ok("bob", "memory.verify", memory_id=str(note.memory_id))
    await team.landed(TEAM)
    cleared = await _surfaces(team)
    assert cleared.pop("ranks") == seen["ranks"]
    assert cleared == {
        "search": {},
        "loom_search": {},
        "pack": "",
        "for_file": {},
        "worklist": [],
        "legends": [0, 0],
    }


async def test_a_parked_page_marks_its_hits(team: _Team) -> None:
    """Fails when a mark is parked with the list, or a page serves its hits without theirs."""
    await _set(team, "bob", STORE, REDIS, memory_type="decision")
    # Each its own service, so none is stored as another's duplicate.
    services = ["billing", "ledger", "harbor", "lantern", "quartz", "meadow", "copper", "summit"]
    for name in services:
        await _set(team, "bob", f"setup/{name}", f"{EXPORT[:-1]} of the {name} {name} service.")
    await _set(team, "bob", STORE, POSTGRES, memory_type="decision")
    await _listed(team)
    asked = {"query": QUERY, "namespace_scope": "this", "top_k": 10}
    whole = await team.ok("bob", "search.query", **asked)
    marked = _said(whole["memory"]["results"])
    assert len(marked) == len(services)
    half = len(json.dumps(whole)) // 2
    cut = await team.ok("bob", "search.query", **asked, reply_chars=half)
    first = _said(cut["memory"]["results"])
    assert 0 < len(first) < len(services)
    page = cut["cut"]["next"]["arguments"] | {"reply_chars": 200_000}

    async def served() -> dict[str, Any] | None:
        out = await team.ok("bob", "search.query", **page)
        return None if out.get("abstain_code") == "page_expired" else out

    # The list is parked by an insert nobody waits for.
    rest = await eventually(served, max_wait=30, description="the parked page")
    assert first | _said(rest["memory"]["results"]) == marked


async def test_a_private_decision_marks_no_note_of_the_team(team: _Team) -> None:
    """Fails when a teammate, or the owner, reads on a team note what only the owner knows was
    replaced."""
    await _replaced(team, "ann", private=True)
    await _listed(team)
    for who in ("bob", "ann"):
        seen = await _surfaces(team, who)
        assert NOTE in dict(seen["ranks"])
        assert SHORT not in json.dumps(seen), who


async def test_a_private_note_is_marked_for_its_owner_alone(team: _Team) -> None:
    """The team's decision marks the note Ann keeps about the team in her own namespace, on
    a read of the team and of her home, and tells nobody else that the note is there."""
    await _set(team, "bob", STORE, REDIS, memory_type="decision")
    await _set(team, "ann", "note/redis", EXPORT, private=True, files=[FILE])
    await _set(team, "bob", STORE, POSTGRES, memory_type="decision")
    await _listed(team)
    seen = await _surfaces(team, "ann")
    text = seen["search"]["note/redis"]
    assert seen["search"] == seen["loom_search"] == seen["for_file"] == {"note/redis": text}
    assert text.startswith(SHORT) and text.endswith(f"({TEAM}/{STORE})")
    assert f"{text}. " in seen["pack"]
    # The queue is the team's: it lists no private note, to her either.
    assert seen["worklist"] == []
    at_home = await team.ok("ann", "memory.search", namespace=HOME, query=QUERY)
    assert _said(at_home["results"]) == {"note/redis": text}
    got = await team.ok(
        "ann", "memory.get", namespace=HOME, agent="helper", memory_key="note/redis"
    )
    assert [m["memory_key"] for m in got["names_replaced"]] == [STORE]
    home_queue = await team.ok(
        "ann", "namespace.worklist", namespace=HOME, kinds=["names_replaced"]
    )
    assert home_queue["entries"] == []
    assert SHORT not in json.dumps(await _surfaces(team, "bob"))
