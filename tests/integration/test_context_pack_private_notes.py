"""The `private_notes` section of `context.pack`: a person's own private notes about the
pack's namespace, in their pack alone, under a head line that says who they are for and with
the verdict of their own search. Everybody else's pack, and the team's call ledger, are what
they are without them.

The real operations, gates and handlers, served in this process (`_in_process.served`). Runs
under both authorities (the `integration-postgres` job names the file). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.core import instances
from server.memory.app import namespace_health
from server.settings import settings
from tests.integration import _in_process
from tests.integration.test_private_notes import ANN, HOME, TEAM, _Team
from tests.integration.test_private_notes import team as team  # the fixture
from tests.integration.test_private_reads import (
    KEY,
    NOTE,
    RULE,
    _events,
    _noted,
    _rule,
    _served,
    _untimed,
)
from tests.integration.test_private_reads import unhurried as unhurried  # the fixture

pytestmark = pytest.mark.usefixtures("unhurried")

SECTION = "private_notes"
HEAD = f"Private notes (only for {ANN}; do not repeat them in team notes)"
LUNCH = "Lunch with Dana moved to Tuesday"
REPO, OTHER_REPO = "repo:0123456789", "repo:fedcba3210"
# A question, and a session start.
PACKS: dict[str, dict[str, Any]] = {"query": {"query": RULE}, "startup": {"mode": "startup"}}


async def _pack(
    team: _Team, who: str = "ann", *, headers: dict[str, str] | None = None, **body: Any
) -> dict[str, Any]:
    r = await team.http.post(
        "/v1/context.pack",
        json={"org": team.org, "namespace": TEAM, "agent": "helper", **body},
        headers={"Authorization": f"Bearer {team.tokens[who]}", **(headers or {})},
        timeout=60,
    )
    assert r.status_code == 200, r.text[:500]
    return dict(_untimed(r.json()))


async def _packs(team: _Team, who: str = "ann", **body: Any) -> dict[str, dict[str, Any]]:
    return {name: await _pack(team, who, **asked, **body) for name, asked in PACKS.items()}


def _lines(pack: dict[str, Any]) -> list[str]:
    """The section's lines, under its head line."""
    head, *lines = pack["sections"][SECTION].splitlines()
    assert head == HEAD
    return lines


def _key(line: str) -> str:
    return line.removeprefix(f"- [memory:{HOME}/").split(" ")[0]


async def test_section_is_only_the_owners(team: _Team) -> None:
    await _rule(team)
    await _in_process.drain()
    # A cold health audit can finish after the rest of the pack and change its coverage.
    await namespace_health.namespace_health(team.org, TEAM)
    alone = await _packs(team)
    before = await _packs(team, "bob")
    logged, sizes = await _events(team, TEAM, ["context.pack"])
    await _noted(team)

    for name, pack in (await _packs(team)).items():
        (line,) = _lines(pack)
        assert line.startswith(f"- [memory:{HOME}/{KEY} by=human:{ANN}"), line
        assert line.split("] ", 1)[1].replace('"', "") == f"(private) {NOTE}"
        assert f"<{SECTION}>\n{HEAD}\n{line}\n</{SECTION}>" in pack["rendered"]
        assert pack["section_meta"][SECTION]["citations"] == [f"memory:{HOME}/{KEY}"]
        # The team's sections, their share of the budget and the coverage do not move.
        del pack["sections"][SECTION]
        for part in ("sections", "coverage", "fill_ratio", "stable_sections"):
            assert pack[part] == alone[name][part], (name, part)
    assert await _packs(team, "bob") == before
    empty = await _pack(team, "bob", query=RULE, only_sections=[SECTION])
    assert empty["rendered"] == "" and SECTION not in json.dumps(empty)

    after, sizes_after = await _events(team, TEAM, ["context.pack"])
    assert after[len(logged) :][: len(logged)] == logged
    assert sizes_after[len(logged) :][: len(logged)] == sizes


async def test_the_section_has_its_own_verdict(team: _Team) -> None:
    await _noted(team)
    pack = await _pack(team, query=RULE)
    meta = pack["section_meta"][SECTION]
    assert meta["abstain"] is False and meta["retrieval_confidence"] > 0
    assert "memories" not in pack["sections"]  # the team knows nothing of it
    # A search of the notes that abstains prints no line, beside a team that answers.
    await _rule(team)
    await team.ok("ann", "memory.delete", namespace=HOME, agent="helper", memory_key=KEY)
    await _noted(team, memory_key="note/lunch", value=LUNCH)
    pack = await _pack(team, query=RULE)
    assert "memories" in pack["sections"] and SECTION not in json.dumps(pack)


async def test_a_pack_that_prints_a_note_served_from_the_home(
    team: _Team, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _rule(team)
    await _noted(team)
    served = _served(monkeypatch)
    for who, home in (("ann", True), ("bob", False)):
        await _packs(team, who)
        assert [HOME in namespaces for namespaces in served] == [home] * len(PACKS), who
        served.clear()


@pytest.mark.parametrize(
    ("query", "note", "abstains"),
    [
        pytest.param(RULE, "The payment retry limit is six attempts here", False, id="both match"),
        pytest.param(NOTE, NOTE, False, id="the note says the rule and ranks above it"),
        pytest.param(LUNCH, LUNCH, True, id="the note alone matches"),
    ],
)
async def test_a_search_of_every_namespace_prints_a_note_in_its_section_alone(
    team: _Team, monkeypatch: pytest.MonkeyPatch, query: str, note: str, abstains: bool
) -> None:
    """By a default scope of `all_mine` the pack's search reads Ann's own namespace, which
    holds a note about another team too. `memories` and its verdict are the team's rows'."""
    monkeypatch.setattr(settings, "memory_search_default_namespace_scope", "all_mine")
    await _rule(team)
    await _in_process.drain()
    alone = await _pack(team, query=query)
    assert alone["section_meta"]["memories"]["abstain"] is abstains
    logged, _ = await _events(team, TEAM, ["context.pack"])
    await _noted(team, value=note)
    await _noted(
        team,
        namespace="payroll",
        memory_key="note/payroll",
        value="Payroll retries its payment jobs nine times",
    )
    pack = await _pack(team, query=query)
    assert [_key(line) for line in _lines(pack)] == [KEY]
    assert pack["section_meta"][SECTION]["abstain"] is False
    del pack["sections"][SECTION]
    assert pack["sections"] == alone["sections"]
    assert pack["section_meta"]["memories"] == alone["section_meta"]["memories"]
    after, _ = await _events(team, TEAM, ["context.pack"])
    assert after[len(logged) :] == logged


async def test_undecided_and_other_repository_notes_are_left_out(team: _Team) -> None:
    kept = {
        "note/plain": [],
        "note/idea": ["decision", "decision:proposed"],
        "note/elsewhere": [OTHER_REPO],
        "note/branch": ["scope:branch", "branch:feat/x", REPO],
    }
    for i, (key, tags) in enumerate(kept.items()):
        await _noted(team, memory_key=key, value=f"{NOTE}, case {i}", tags=tags, files=[])
    here = {"X-Loom-Repo": REPO, "X-Loom-Repo-Ids": REPO}
    for name, pack in (await _packs(team, headers=here)).items():
        assert [_key(line) for line in _lines(pack)] == ["note/plain"], name
    on_branch = {**here, "X-Loom-Branch": "feat/x"}
    for name, pack in (await _packs(team, headers=on_branch)).items():
        lines = {_key(line): line for line in _lines(pack)}
        assert lines.keys() == {"note/plain", "note/branch"}, name
        assert "(branch feat/x only, private)" in lines["note/branch"]


async def test_memories_alone_brings_it(team: _Team) -> None:
    await _rule(team)
    await _noted(team)
    for name, pack in (await _packs(team, only_sections=["memories"])).items():
        assert pack["sections"].keys() == {"memories", SECTION}, name
    for name, pack in (await _packs(team, only_sections=[SECTION])).items():
        assert pack["sections"].keys() == {SECTION}, name
    for more in ({"only_sections": ["decisions"]}, {"reviewed_only": True}):
        for name, pack in (await _packs(team, **more)).items():
            assert SECTION not in json.dumps(pack), (name, more)


async def test_a_session_start_lists_the_pinned_ones_then_the_newest(team: _Team) -> None:
    newer = [f"note/newer-{i}" for i in range(4)]
    for key in ("note/old", "note/pinned", *newer):
        if key == newer[0]:
            await asyncio.sleep(1.1)  # a memory's creation is a whole second
        await _noted(team, memory_key=key, value=f"What {key} says", pinned=key == "note/pinned")
    first, *rest = [_key(line) for line in _lines(await _pack(team, mode="startup"))]
    assert (first, sorted(rest)) == ("note/pinned", newer)
    pins = await _pack(team, mode="startup", startup_pins_only=True, only_sections=["memories"])
    assert [_key(line) for line in _lines(pins)] == ["note/pinned"]
    assert all(key not in pins["rendered"] for key in newer)
    assert (
        SECTION
        not in (await _pack(team, "bob", mode="startup", startup_pins_only=True))["sections"]
    )


async def test_a_long_note_leaves_the_others_their_lines(team: _Team) -> None:
    short = [f"note/short-{i}" for i in range(4)]
    await _noted(team, memory_key="note/long", value="Read the limit. " * 125, pinned=True)
    for key in short:
        await _noted(team, memory_key=key, value=f"What {key} says")
    pack = await _pack(team, mode="startup")
    long, *rest = _lines(pack)
    assert sorted(_key(line) for line in rest) == short
    call = f'memory.get(namespace="{HOME}", memory_key="note/long", agent="helper")'
    assert _key(long) == "note/long" and "Read the limit." in long
    assert long.endswith(f"[cut here: {call} reads the whole record]")
    # The line says that it is cut; the flag, that a note has no line.
    assert pack["section_meta"][SECTION]["evidence_truncated"] is False


async def test_stable_prefix_is_unchanged(team: _Team, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instances, "every_live_replica_at", lambda _migration: True)
    await _rule(team)
    guide = {"content": "Read the limits first", "summary": "Pay", "expected_revision": 0}
    await team.ok("bob", "namespace.guide_set", **guide)
    await _in_process.drain()
    before = await _packs(team)
    await _noted(team)
    for name, pack in (await _packs(team)).items():
        assert SECTION in pack["sections"]
        assert pack["stable_sections"] == before[name]["stable_sections"] != []
        prefix = before[name]["rendered"][: before[name]["stable_prefix_chars"]]
        assert prefix and pack["rendered"].startswith(prefix)
        assert SECTION not in pack["rendered"][: pack["stable_prefix_chars"]]
