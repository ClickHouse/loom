"""The control state of a build from a base: one document per namespace, each step a
compare-and-set on `rev` (`server/code/app/index/seed_state.py`)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.code.app.index import seed_state
from server.core import control_state as cs

pytestmark = pytest.mark.asyncio

ORG, NS = "o", "code-feat"


def _body(control: Any) -> dict[str, Any]:
    return control.doc(ORG, NS)


async def test_an_offer_makes_the_document_and_a_second_offer_replaces_it(
    seed_control: Any,
) -> None:
    await seed_state.offer(ORG, NS, ["code-main"])
    assert _body(seed_control)["phase"] == "choose" and seed_control.rev(ORG, NS) == 1
    await seed_state.offer(ORG, NS, ["code-other"])
    assert _body(seed_control)["candidates"] == ["code-other"] and seed_control.rev(ORG, NS) == 2
    await seed_state.offer(ORG, NS, [])
    assert _body(seed_control) == {}


async def test_a_step_moves_the_document_only_from_a_running_phase(seed_control: Any) -> None:
    seed_control.seed(ORG, NS, phase="heal", base="code-main", chunk_id_seed="code-main")
    rev = await seed_state.advance(ORG, NS, "edges", expect=seed_state.RUNNING, through="a")
    assert rev == 2 and _body(seed_control)["phase"] == "edges"
    assert _body(seed_control)["chunk_id_seed"] == "code-main", "the stable facts stay"
    # the transient detail of the phase left is dropped with the phase
    await seed_state.advance(ORG, NS, "heal", expect=seed_state.RUNNING, tries={"a": 1})
    assert "through" not in _body(seed_control)


@pytest.mark.parametrize("phase", ["done", "giving_up", "choose", ""])
async def test_a_stale_seeder_cannot_move_a_cursor_past_a_clear(
    seed_control: Any, phase: str
) -> None:
    """A seeder that read `heal` and was cleared or given up meanwhile decides again from the
    document it finds, and a step the document no longer allows writes nothing."""
    if phase:
        seed_control.seed(ORG, NS, phase=phase, base="code-main")
    before = (seed_control.rev(ORG, NS), _body(seed_control))
    with pytest.raises(seed_state.SeedMoved):
        await seed_state.advance(ORG, NS, "edges", expect=seed_state.RUNNING, through="a")
    with pytest.raises(seed_state.SeedMoved):
        await seed_state.complete(ORG, NS, built_from="code-main")
    assert (seed_control.rev(ORG, NS), _body(seed_control)) == before


async def test_two_seeders_that_read_one_phase_one_lands(seed_control: Any) -> None:
    """The contract's race on the seed document: both read `heal` at one `rev`; the write of
    the slower one loses, and it decides again from what the first wrote."""
    seed_control.seed(ORG, NS, phase="heal", base="code-main")
    state = cs.control_state()
    both_read = asyncio.Barrier(2)
    seen: list[str] = []

    async def seeder(through: str) -> None:
        async def decide(cur: cs.Versioned | None) -> cs.Change[None]:
            assert cur is not None
            seen.append(cur.body["phase"])
            if len(seen) <= 2:
                await both_read.wait()
            if cur.body["phase"] != "heal":
                return cs.keep(None)
            return cs.write({**cur.body, "phase": "edges", "through": through}, None)

        await cs.mutate(state, seed_state.key_for(ORG, NS), decide)

    await asyncio.gather(seeder("a"), seeder("b"))
    assert seen[:2] == ["heal", "heal"] and seen[2] == "edges"
    assert seed_control.rev(ORG, NS) == 2 and _body(seed_control)["phase"] == "edges"


async def test_settle_keeps_the_base_and_drops_the_rest(seed_control: Any) -> None:
    seed_control.seed(
        ORG,
        NS,
        phase="heal",
        base="code-main",
        differing=3,
        chunk_id_seed="code-main",
        carried_from="code-main",
        copy_mark=9,
        tries={"a": 1},
    )
    await seed_state.settle(ORG, NS, full="why")
    body = _body(seed_control)
    assert set(body) == {"phase", "base", "differing", "full", "at"} and body["phase"] == "done"
    rev = seed_control.rev(ORG, NS)
    await seed_state.settle(ORG, NS, full="why")
    assert seed_control.rev(ORG, NS) == rev, "a document that already says it is not written"
    await seed_state.settle(ORG, "code-none")
    assert seed_control.doc(ORG, "code-none") == {}, "a namespace with no document gets none"


async def test_complete_keeps_the_seed_and_releases_the_carried_state(seed_control: Any) -> None:
    seed_control.seed(
        ORG, NS, phase="finish", base="code-main", chunk_id_seed="code-main", carried_from="x"
    )
    await seed_state.complete(ORG, NS, built_from="code-main")
    body = _body(seed_control)
    assert body["phase"] == "done" and body["chunk_id_seed"] == "code-main"
    assert "carried_from" not in body


async def test_the_sweep_takes_a_done_document_of_a_namespace_with_no_head(
    seed_control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    heads: dict[str, str] = {"code-built": "a" * 40}

    class _Repo:
        async def get_state(self, org: str, ns: str, key: str) -> str:
            return heads.get(ns, "")

    monkeypatch.setattr("server.code.store.index.CodeRepo", _Repo)
    old = int(time.time()) - 2 * 3600
    seed_control.seed(ORG, "code-gone", phase="done", chunk_id_seed="b", at=old)
    seed_control.seed(ORG, "code-built", phase="done", chunk_id_seed="b", at=old)
    seed_control.seed(ORG, "code-young", phase="done", chunk_id_seed="b", at=int(time.time()))
    seed_control.seed(ORG, "code-live", phase="heal", at=old)

    assert await cs.sweep_dead() == 1
    assert seed_control.doc(ORG, "code-gone") == {}
    for kept in ("code-built", "code-young", "code-live"):
        assert seed_control.doc(ORG, kept), kept


async def test_the_rows_an_earlier_build_kept_become_documents_once(
    seed_control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A published branch keeps its chunk-id seed; a build in flight is given up; what
    another build finished and a choose with no candidates leave no document; a repeat
    changes nothing."""
    rows = {
        "chunk_id_seed": {
            (ORG, "code-pub"): "code-main",
            (ORG, "code-mid"): "code-main",
            (ORG, "code-n1"): "code-main",
            (ORG, "code-choose"): "code-main",
            (ORG, "code-own"): "code-own",
        },
        "seed_cursor": {
            (ORG, "code-mid"): "heal",
            (ORG, "code-n1"): "heal",
            (ORG, "code-choose"): "choose",
        },
        "seed_from": {(ORG, "code-pub"): "code-main", (ORG, "code-mid"): "code-main"},
        "seed_carried_from": {(ORG, "code-mid"): "code-main"},
        "git_head": {(ORG, "code-pub"): "a" * 40, (ORG, "code-n1"): "a" * 40},
    }

    class _Repo:
        async def state_values_for_keys(self, keys: list[str]) -> Any:
            return {k: rows.get(k, {}) for k in keys}

    monkeypatch.setattr(seed_state, "_loaded_earlier", False)
    await seed_state.load_earlier(_Repo())
    assert seed_control.doc(ORG, "code-pub")["phase"] == "done"
    assert seed_control.doc(ORG, "code-pub")["chunk_id_seed"] == "code-main"
    mid = seed_control.doc(ORG, "code-mid")
    assert mid["phase"] == "giving_up" and mid["carried_from"] == "code-main"
    for none in ("code-n1", "code-choose", "code-own"):
        assert seed_control.doc(ORG, none) == {}, none

    writes = len(seed_control.writes)
    monkeypatch.setattr(seed_state, "_loaded_earlier", False)
    await seed_state.load_earlier(_Repo())
    assert len(seed_control.writes) == writes, "a strict create over a document changes nothing"
