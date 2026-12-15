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

    from server.code.app.index import erasing

    async def _not_erasing(org: str, ns: str, since_s: int) -> bool:
        return False

    monkeypatch.setattr(erasing, "erased_since", _not_erasing, raising=False)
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


async def test_the_publication_generation_differs_across_erase_and_recreate(
    seed_control: Any,
) -> None:
    from server.code.app import common

    pair = (ORG, NS)
    await seed_state.offer(ORG, NS, ["code-main"])
    epoch = _body(seed_control)["epoch"]
    rev = seed_control.rev(ORG, NS)
    assert epoch
    _, first = await common._publication([pair])
    assert first[pair] == (epoch, rev)
    await seed_state.advance(
        ORG, NS, seed_state.COPY, expect=(seed_state.CHOOSE,), base="code-main"
    )
    assert _body(seed_control)["epoch"] == epoch, "the epoch is kept across advances"
    assert seed_state.generation(await seed_state.read(ORG, NS)) == (epoch, rev + 1)
    await seed_state.forget(ORG, NS)
    await seed_state.offer(ORG, NS, ["code-main"])
    again = _body(seed_control)["epoch"]
    assert again and again != epoch
    _, second = await common._publication([pair])
    assert second[pair][0] == again and second[pair] != first[pair]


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


async def test_load_earlier_refuses_and_removes_documents_against_a_recorded_erasure(
    seed_control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import erasing

    rows = {
        "chunk_id_seed": {
            (ORG, "code-erased"): "code-main",
            (ORG, "code-raced"): "code-main",
            (ORG, "code-ok"): "code-main",
        },
        "seed_cursor": {},
        "seed_from": {},
        "git_head": {
            (ORG, "code-erased"): "a" * 40,
            (ORG, "code-raced"): "a" * 40,
            (ORG, "code-ok"): "a" * 40,
        },
    }

    class _Repo:
        async def state_values_for_keys(self, keys: list[str]) -> Any:
            return {k: rows.get(k, {}) for k in keys}

    seen: dict[str, int] = {}

    async def erased_since(org: str, ns: str, since_s: int) -> bool:
        if ns == "code-erased":
            return True
        if ns == "code-raced":
            seen[ns] = seen.get(ns, 0) + 1
            return seen[ns] > 1  # false before the create, true after it
        return False

    monkeypatch.setattr(erasing, "erased_since", erased_since, raising=False)
    monkeypatch.setattr(seed_state, "_loaded_earlier", False)
    await seed_state.load_earlier(_Repo())
    for ns in ("code-erased", "code-raced"):
        assert seed_state.key_for(ORG, ns) not in seed_control.docs, ns
    assert seed_control.doc(ORG, "code-ok")["phase"] == "done"
    assert seen.get("code-raced") == 2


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


async def test_the_erasure_census_counts_seed_documents_and_reopens_the_purge_step() -> None:
    from server.code.app.index import seed_state as state
    from server.erasure.store import census as erasure_census

    key = erasure_census.SEED_DOCUMENTS
    assert key in erasure_census.census_tables("namespace")
    assert key not in erasure_census.census_tables("user_id")
    assert key in erasure_census.step_owners("namespace")["code_index.purge"]
    assert "code_index.purge" in erasure_census.steps_to_reopen({key: 1}, "namespace")
    assert key == "control_state.seed_documents" and state.PREFIX == "seed/"


async def test_the_sweep_caches_live_heads_and_bounds_head_reads(
    seed_control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    calls: list[str] = []

    class _Repo:
        async def get_state(self, org: str, ns: str, key: str) -> str:
            calls.append(ns)
            return "a" * 40

    monkeypatch.setattr("server.code.store.index.CodeRepo", _Repo)
    old = int(time.time()) - 2 * 3600
    seed_control.seed(ORG, "code-live", phase="done", chunk_id_seed="b", at=old)
    assert await cs.sweep_dead() == 0
    assert calls == ["code-live"]
    assert await cs.sweep_dead() == 0
    assert calls == ["code-live"], "a live head is cached across sweeps"
    for i in range(40):
        seed_control.seed(ORG, f"code-many-{i}", phase="done", chunk_id_seed="b", at=old)
    before = len(calls)
    assert await cs.sweep_dead() == 0
    fresh = calls[before:]
    assert "code-live" not in fresh
    assert 0 < len(fresh) <= seed_state._HEAD_QUERY_BUDGET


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


async def test_note_does_not_resurrect_a_done_document(seed_control: Any) -> None:
    seed_control.seed(ORG, "code-feat", phase="done", base="code-main")
    rev = seed_control.rev(ORG, "code-feat")
    await seed_state.note(ORG, "code-feat", phase=seed_state.GIVING_UP, full="why")
    assert _body(seed_control)["phase"] == "done" and "full" not in _body(seed_control)
    assert seed_control.rev(ORG, "code-feat") == rev


async def test_note_replayed_with_the_same_fields_writes_nothing(seed_control: Any) -> None:
    seed_control.seed(ORG, "code-feat", phase="heal", base="code-main")
    await seed_state.note(ORG, "code-feat", carried_from="code-main")
    rev = seed_control.rev(ORG, "code-feat")
    await seed_state.note(ORG, "code-feat", carried_from="code-main")
    assert seed_control.rev(ORG, "code-feat") == rev


async def test_advance_replayed_with_the_same_phase_and_detail_writes_nothing(
    seed_control: Any,
) -> None:
    seed_control.seed(ORG, "code-feat", phase="heal", base="code-main")
    await seed_state.advance(
        ORG, "code-feat", "edges", expect=(seed_state.HEAL, seed_state.EDGES), through="a"
    )
    rev = seed_control.rev(ORG, "code-feat")
    await seed_state.advance(
        ORG, "code-feat", "edges", expect=(seed_state.HEAL, seed_state.EDGES), through="a"
    )
    assert seed_control.rev(ORG, "code-feat") == rev


async def test_advance_keeps_the_newer_tries_of_a_superseding_writer(
    seed_control: Any,
) -> None:
    seed_control.seed(
        ORG, "code-feat", phase="heal", base="code-main", head="c" * 40, tries={"a": 2}
    )
    await seed_state.advance(
        ORG,
        "code-feat",
        seed_state.HEAL,
        expect=(seed_state.HEAL,),
        head="c" * 40,
        tries={"a": 1},
    )
    assert _body(seed_control)["tries"] == {"a": 2}


async def test_advance_does_not_carry_old_head_tries_or_retired_after_a_head_move(
    seed_control: Any,
) -> None:
    """A build moved to a new head heals its files afresh: the old head's spent tries,
    retired paths and unindexable blobs do not merge into the new head's document."""
    p = "src/x.py"
    seed_control.seed(
        ORG,
        "code-feat",
        phase="heal",
        base="code-main",
        copy_mark=100,
        head="a" * 40,
        tries={p: 2},
        unindexable={p: "old-blob"},
        retired=[p],
    )
    await seed_state.advance(
        ORG,
        "code-feat",
        seed_state.HEAL,
        expect=(seed_state.HEAL,),
        head="b" * 40,
        copy_mark=100,
        tries={},
        unindexable={p: "new-blob"},
        retired=[],
    )
    body = _body(seed_control)
    assert body["head"] == "b" * 40
    assert body.get("tries", {}) == {}
    assert p not in body.get("retired", [])
    assert body.get("unindexable") == {p: "new-blob"}, "the old blob does not mask the new one"


async def test_complete_replayed_on_the_done_document_it_wrote_writes_nothing(
    seed_control: Any,
) -> None:
    seed_control.seed(ORG, "code-feat", phase="finish", base="code-main", chunk_id_seed="code-main")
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


async def test_load_earlier_binds_the_erasure_fence_to_the_snapshot(
    seed_control: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import erasing

    rows = {
        "chunk_id_seed": {(ORG, "code-closed"): "code-main"},
        "seed_cursor": {},
        "seed_from": {},
        "git_head": {(ORG, "code-closed"): "a" * 40},
    }
    clock = {"t": 1000}

    class _Repo:
        async def state_values_for_keys(self, keys: list[str]) -> Any:
            clock["t"] = 2000  # the snapshot read happens after the fence's instant
            return {k: rows.get(k, {}) for k in keys}

    seen: list[int] = []

    async def erased_since(org: str, ns: str, since_s: int) -> bool:
        seen.append(since_s)
        return True

    monkeypatch.setattr(erasing, "erased_since", erased_since, raising=False)
    monkeypatch.setattr("server.code.app.index.seed_state.time.time", lambda: clock["t"])
    monkeypatch.setattr(seed_state, "_loaded_earlier", False)
    await seed_state.load_earlier(_Repo())
    assert seen and seen[0] == 1000, "the fence is bound to the snapshot instant, not now"
    assert seed_control.doc(ORG, "code-closed") == {}
    monkeypatch.setattr("server.code.app.index.seed_state.time.time", __import__("time").time)


async def test_the_import_fence_reads_the_org_deletion_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import erasing
    from server.erasure.app import ledger_reads
    from server.erasure.store import org_deletions

    async def unfinished(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def retired(orgs: list[str]) -> list[str]:
        return list(orgs)

    monkeypatch.setattr(ledger_reads, "unfinished_reaching", unfinished)
    monkeypatch.setattr(org_deletions, "retired_orgs", retired)
    assert await erasing.erased_since(ORG, "code-feat", 1000)
