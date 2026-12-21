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
    stable = {"base": "code-main", "chunk_id_seed": "code-main", "head": "a" * 40, "differing": 3}
    seed_control.seed(ORG, NS, phase="copy", candidates=["code-main"], **stable)
    rev = await seed_state.advance(ORG, NS, "repair", expect=(seed_state.COPY,))
    body = _body(seed_control)
    assert rev == 2 and body["phase"] == "repair"
    assert {k: body.get(k) for k in stable} == stable and "candidates" not in body


@pytest.mark.parametrize("phase", ["done", "giving_up", "choose", ""])
async def test_a_stale_seeder_cannot_move_a_cursor_past_a_clear(
    seed_control: Any, phase: str
) -> None:
    """A seeder that read `copy` and was cleared or given up meanwhile decides again from the
    document it finds, and a step the document no longer allows writes nothing."""
    if phase:
        seed_control.seed(ORG, NS, phase=phase, base="code-main")
    before = (seed_control.rev(ORG, NS), _body(seed_control))
    with pytest.raises(seed_state.SeedMoved):
        await seed_state.advance(ORG, NS, "repair", expect=seed_state.RUNNING)
    with pytest.raises(seed_state.SeedMoved):
        await seed_state.complete(ORG, NS, built_from="code-main")
    assert (seed_control.rev(ORG, NS), _body(seed_control)) == before


async def test_two_seeders_that_read_one_phase_one_lands(seed_control: Any) -> None:
    """The contract's race on the seed document: both read `copy` at one `rev`; the write of
    the slower one loses, and it decides again from what the first wrote."""
    seed_control.seed(ORG, NS, phase="copy", base="code-main")
    state = cs.control_state()
    both_read = asyncio.Barrier(2)
    seen: list[str] = []

    async def seeder(through: str) -> None:
        async def decide(cur: cs.Versioned | None) -> cs.Change[None]:
            assert cur is not None
            seen.append(cur.body["phase"])
            if len(seen) <= 2:
                await both_read.wait()
            if cur.body["phase"] != "copy":
                return cs.keep(None)
            return cs.write({**cur.body, "phase": "repair", "head": through}, None)

        await cs.mutate(state, seed_state.key_for(ORG, NS), decide)

    await asyncio.gather(seeder("a"), seeder("b"))
    assert seen[:2] == ["copy", "copy"] and seen[2] == "repair"
    assert seed_control.rev(ORG, NS) == 2 and _body(seed_control)["phase"] == "repair"


async def test_settle_keeps_the_base_and_drops_the_rest(seed_control: Any) -> None:
    seed_control.seed(
        ORG,
        NS,
        phase="repair",
        head="a" * 40,
        base="code-main",
        differing=3,
        chunk_id_seed="code-main",
    )
    await seed_state.settle(ORG, NS, full="why")
    body = _body(seed_control)
    assert set(body) == {"phase", "base", "differing", "full", "at"} and body["phase"] == "done"
    rev = seed_control.rev(ORG, NS)
    await seed_state.settle(ORG, NS, full="why")
    assert seed_control.rev(ORG, NS) == rev, "a document that already says it is not written"
    await seed_state.settle(ORG, "code-none")
    assert seed_control.doc(ORG, "code-none") == {}, "a namespace with no document gets none"


async def test_complete_keeps_the_seed_and_releases_the_build(seed_control: Any) -> None:
    seed_control.seed(
        ORG, NS, phase="repair", base="code-main", chunk_id_seed="code-main", head="a" * 40
    )
    await seed_state.complete(ORG, NS, built_from="code-main")
    body = _body(seed_control)
    assert body["phase"] == "done" and body["chunk_id_seed"] == "code-main"
    assert "head" not in body


async def test_forget_retries_and_raises_when_the_delete_does_not_land(
    seed_control: Any,
) -> None:
    from server.core.errors import OverloadedError

    await seed_state.offer(ORG, NS, ["code-main"])
    original = seed_control.delete_if

    async def refused(key: str, rev: int, gen: str) -> bool:
        return False

    seed_control.delete_if = refused
    with pytest.raises(OverloadedError):
        await seed_state.forget(ORG, NS)
    assert _body(seed_control), "the document is still there"
    seed_control.delete_if = original
    await seed_state.forget(ORG, NS)
    assert _body(seed_control) == {}


async def test_count_and_forget_org_seed_documents(seed_control: Any) -> None:
    await seed_state.offer(ORG, "code-a", ["code-main"])
    await seed_state.offer(ORG, "code-b", ["code-main"])
    await seed_state.offer("other", "code-a", ["code-main"])
    assert await seed_state.count_namespaces(ORG, ["code-a"]) == 1
    assert await seed_state.count_namespaces(ORG, ["code-a", "code-b"]) == 2
    assert await seed_state.count_org(ORG) == 2
    assert await seed_state.forget_org(ORG) == 2
    assert await seed_state.count_org(ORG) == 0
    assert seed_control.doc("other", "code-a")


async def test_an_org_whose_name_holds_the_separator_keeps_its_neighbours_documents(
    seed_control: Any,
) -> None:
    await seed_state.offer("acme", "code-a", ["code-main"])
    await seed_state.offer("acme:eu", "code-a", ["code-main"])
    await seed_state.offer("acme:eu", "code-b", ["code-main"])
    assert await seed_state.count_org("acme") == 1
    assert await seed_state.count_org("acme:eu") == 2
    assert await seed_state.count_namespaces("acme", ["code-a", "code-b"]) == 1
    assert await seed_state.forget_org("acme") == 1
    assert await seed_state.count_org("acme:eu") == 2
    assert seed_control.doc("acme:eu", "code-b")
    assert await seed_state.forget_org("acme:eu") == 2


async def test_a_retired_namespace_leaves_no_seed_behind(seed_control: Any) -> None:
    from server.code.app.index import id_seed

    id_seed.reset()
    for i in range(25):
        await seed_state.offer(ORG, f"code-b{i}", ["code-main"])
        id_seed.remember(ORG, f"code-b{i}", "code-main")
    id_seed.remember(ORG, "code-live", "code-main")
    for i in range(24):
        await seed_state.forget(ORG, f"code-b{i}")
    assert await seed_state.forget_org(ORG) == 1
    assert id_seed._SEEDS == {(ORG, "code-live"): "code-main"}
    id_seed.reset()


async def test_an_erasure_after_the_move_to_postgres_takes_the_documents_the_boot_left(
    seed_control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first boot under Postgres copies the documents and leaves the KeeperMap rows
    frozen: the namespace and the org erasure remove them there too, and the census counts
    both stores."""
    from server.core import pg
    from server.erasure.store import census
    from tests.unit.ctl_fake import FakeControlState

    keeper = FakeControlState()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(cs, "KeeperControlState", lambda ch=None: keeper)
    for control in (seed_control, keeper):
        control.seed(ORG, "code-a", phase="done", chunk_id_seed="code-main")
    keeper.seed(ORG, "code-b", phase="done")

    assert await census.seed_documents_residue(ORG, ["code-a"]) == 2
    assert await seed_state.count_org(ORG) == 3

    await seed_state.forget(ORG, "code-a")
    assert await census.seed_documents_residue(ORG, ["code-a"]) == 0
    assert keeper.doc(ORG, "code-a") == {} and seed_control.doc(ORG, "code-a") == {}

    await seed_state.forget_org(ORG)
    assert keeper.doc(ORG, "code-b") == {}
    assert await seed_state.count_org(ORG) == 0


async def test_the_erasure_census_counts_seed_documents_and_reopens_the_purge_step() -> None:
    from server.code.domain.index.seed_document import key_for
    from server.erasure.store import census as erasure_census

    key = erasure_census.SEED_DOCUMENTS
    assert key in erasure_census.census_tables("namespace")
    assert key not in erasure_census.census_tables("user_id")
    assert key in erasure_census.step_owners("namespace")["code_index.purge"]
    assert "code_index.purge" in erasure_census.steps_to_reopen({key: 1}, "namespace")
    assert key == "control_state.seed_documents" and key_for("o", "n") == "seed/o:n"


async def test_offer_does_not_move_a_running_build_back_to_choose(seed_control: Any) -> None:
    await seed_state.offer(ORG, "code-feat", ["code-main"])
    await seed_state.advance(
        ORG, "code-feat", seed_state.COPY, expect=(seed_state.CHOOSE,), base="code-main"
    )
    rev = seed_control.rev(ORG, "code-feat")
    await seed_state.offer(ORG, "code-feat", ["code-main"])
    assert _body(seed_control)["phase"] == seed_state.COPY
    assert seed_control.rev(ORG, "code-feat") == rev
    await seed_state.forget(ORG, "code-feat")


async def test_offer_replayed_on_choose_writes_nothing(seed_control: Any) -> None:
    await seed_state.offer(ORG, "code-feat", ["code-main"])
    rev = seed_control.rev(ORG, "code-feat")
    await seed_state.offer(ORG, "code-feat", ["code-main"])
    assert seed_control.rev(ORG, "code-feat") == rev
    await seed_state.forget(ORG, "code-feat")


async def test_advance_replayed_with_the_same_phase_and_detail_writes_nothing(
    seed_control: Any,
) -> None:
    seed_control.seed(ORG, "code-feat", phase="copy", base="code-main")
    await seed_state.advance(ORG, "code-feat", "repair", expect=seed_state.RUNNING, head="a" * 40)
    rev = seed_control.rev(ORG, "code-feat")
    await seed_state.advance(ORG, "code-feat", "repair", expect=seed_state.RUNNING, head="a" * 40)
    assert seed_control.rev(ORG, "code-feat") == rev


async def test_complete_replayed_on_the_done_document_it_wrote_writes_nothing(
    seed_control: Any,
) -> None:
    seed_control.seed(ORG, "code-feat", phase="repair", base="code-main", chunk_id_seed="code-main")
    await seed_state.complete(ORG, "code-feat", built_from="code-main")
    rev = seed_control.rev(ORG, "code-feat")
    await seed_state.complete(ORG, "code-feat", built_from="code-main")
    assert _body(seed_control)["phase"] == "done"
    assert seed_control.rev(ORG, "code-feat") == rev


async def test_delete_verified_never_follows_a_changed_incarnation(
    seed_control: Any,
) -> None:
    from server.code.app.index import seed_state as state
    from server.core.errors import OverloadedError

    await state.offer(ORG, "code-feat", ["code-main"])
    doc = await state.read(ORG, "code-feat")
    assert doc is not None
    key = doc.key
    original = seed_control.delete_if
    first = True

    async def replaced(key_: str, rev: int, gen: str) -> bool:
        nonlocal first
        if first:
            first = False
            seed_control.docs[key_] = (1, "new-incarnation", {"phase": "done"})
            return False
        return await original(key_, rev, gen)

    seed_control.delete_if = replaced
    with pytest.raises(OverloadedError):
        await state._delete_verified(seed_control, key, doc.rev, doc.gen)
    assert key in seed_control.docs
    assert seed_control.docs[key][1] == "new-incarnation", "the replacement document survives"
    seed_control.docs.pop(key)
