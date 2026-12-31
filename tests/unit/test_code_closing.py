"""code/app/closing.py: the closing links a sync writes beside the ledger rows, the
catch-up that derives every change whose record is behind, the derivation records a
batch writes after its rows, and the readers that give closure from links."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import inspect
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.clients.github import GitHubError
from server.code.app import closing
from server.code.domain import pr_links
from server.code.domain.pr_lexemes import BODY_EXCERPT_CHARS
from server.core import naming, request_work
from server.core.hashing import sha256_text
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.app.item_links_read import (
    EVERY_EXTRACTOR,
    Derivation,
    LinkScope,
    OwnedEnd,
    StrongOnly,
    authority_terms,
)
from server.knowledge.app.item_links_write import Asserted
from server.knowledge.domain.item_links import Authority, ItemRef
from server.knowledge.domain.source_profile import digest_text
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store.documents import DocumentRow
from server.observability import degradations
from server.operations.base import Role
from server.workers import pass_context
from tests.fixtures.links.link_world import LinkWorld
from tests.unit.code_closing_fakes import CFG, NS, ORG, REPO, World, issue, ledger_row, totals
from tests.unit.code_closing_fakes import world as world  # the fixture
from tests.unit.test_code_history_intent import _Embedder, _SearchRepo
from tests.unit.test_item_links_write import REMOVAL, Store, deleted, doc, labelled, stored
from tests.unit.test_item_links_write import links as links  # the fixture

CUT = "x" * BODY_EXCERPT_CHARS  # an excerpt cut where the ledger cuts it


def _owner(n: int) -> str:
    return pr_links.owner_of(pr_links.change_address(REPO, n))


def _at_rules() -> str:
    """The digest of a record derived from a change's whole text under the current rules."""
    return digest_text({pr_links.CLOSING_CLASS: pr_links.rules_digest()})


def _closes(owned: Asserted) -> list[str]:
    return [a.to_address for a in owned.assertions]


async def _closed() -> bool:
    return False


def _reader() -> AuthInfo:
    return AuthInfo(
        subject="ada",
        org=ORG,
        namespaces=(NS,),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


# ---- record ---------------------------------------------------------------------------


async def test_record_asserts_the_rows_from_their_full_descriptions_in_one_batch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    async def batch(owned: Sequence[Asserted], **kw: Any) -> None:
        calls.append({"owned": list(owned), **kw})

    monkeypatch.setattr(item_links_write, "assert_batch", batch)
    full = f"{CUT}\nCloses #12"
    await closing.record(CFG, [ledger_row(7, CUT), ledger_row(8, "Fixes #3")], {7: full})
    (call,) = calls
    seven, eight = call["owned"]
    assert seven.item == ItemRef(ORG, NS, _owner(7), 107, "code.closing")
    assert _closes(seven) == [issue(12)] and seven.content_sha256 == sha256_text(full)
    # a row with no body fetched is read from its excerpt
    assert _closes(eight) == [issue(3)] and eight.content_sha256 == sha256_text("Fixes #3")
    assert call["writer"] == pr_links.CLOSING_WRITER
    assert call["asserters"] == pr_links.ASSERTER_CLASS
    assert call["record_digests"] == {"closing": pr_links.rules_digest()}


async def test_record_derives_nothing_from_a_row_kept_without_its_text(world: World) -> None:
    """A row whose author an entry keeps out is written with its text emptied: its links
    come from that, as the catch-up and a speaker erasure derive them, never from the
    description the sync fetched."""
    await closing.record(CFG, [ledger_row(7, "")], {7: "Closes #12"})
    ((seven,),) = world.batches
    assert seven.assertions == [] and seven.content_sha256 == sha256_text("")


async def test_record_never_fails_the_ledger_write(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.fail = True
    with caplog.at_level(logging.WARNING, logger="loom.workers.code_pr_history"):
        await closing.record(CFG, [ledger_row(7, "Fixes #3")], {})
    assert world.derived() == [[7]] and "deferred: ConnectionError" in caplog.text


async def test_record_for_an_entry_with_a_bare_name_writes_nothing(world: World) -> None:
    """An entry named with no owner, such as a mirror's bare name, has no address for its
    changes or issues: nothing would read, catch up or retract links written under one."""
    cfg = SimpleNamespace(
        org=ORG, namespace=NS, repo="widgets", remote_repo="widgets", label="widgets"
    )
    await closing.record(cfg, [ledger_row(7, "Fixes #3")], {})
    assert world.batches == []


async def test_record_before_the_gate_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(item_links_write, "links_open", _closed)
    await closing.record(CFG, [ledger_row(7, "Fixes #3")], {})
    assert world.batches == []


# ---- catch_up -------------------------------------------------------------------------


async def test_catch_up_before_the_gate_reads_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(item_links_write, "links_open", _closed)
    world.rows = {7: ledger_row(7, "Fixes #3")}
    assert await closing.catch_up(CFG, world) == 0
    assert world.reads == [] and world.batches == []


async def test_catch_up_derives_the_rows_with_no_record_then_reads_one_aggregate(
    world: World,
) -> None:
    """A row an older build wrote has no record: it is derived. Once every row is current
    the ledger's generation is kept, and an unchanged ledger costs one aggregate read."""
    world.rows = {n: ledger_row(n, f"Fixes #{n + 10}") for n in (1, 2)}
    assert await closing.catch_up(CFG, world) == 2
    assert world.derived() == [[2, 1]]
    assert [_closes(o) for o in world.batches[0]] == [[issue(12)], [issue(11)]]
    world.reads.clear()
    assert await closing.catch_up(CFG, world) == 0
    assert world.reads == ["generation"] and len(world.batches) == 1
    # a rewritten row moves the generation: it alone is derived again
    world.rows[2] = ledger_row(2, "Fixes #20", version=900)
    assert await closing.catch_up(CFG, world) == 1
    assert world.derived()[-1] == [2] and _closes(world.batches[-1][0]) == [issue(20)]


async def test_rows_a_sync_recorded_cost_two_aggregates_and_no_record_read(
    world: World,
) -> None:
    """A sync's `record` derives the rows it writes: the generation moves, but the records
    hold every row at its version under this rules digest, so the catch-up keeps the new
    generation without reading a version or a record."""
    world.rows = {1: ledger_row(1, "Fixes #11")}
    await closing.catch_up(CFG, world)
    world.rows[2] = ledger_row(2, "Fixes #12")
    await closing.record(CFG, [world.rows[2]], {})
    world.reads.clear()
    assert await closing.catch_up(CFG, world) == 0
    assert world.reads == ["generation", "totals"] and closing.STATE_KEY in world.state
    world.reads.clear()
    assert await closing.catch_up(CFG, world) == 0 and world.reads == ["generation"]
    # a row written with no record is behind: the counts differ, and it is read and derived
    world.rows[3] = ledger_row(3, "Fixes #13")
    assert await closing.catch_up(CFG, world) == 1 and world.derived()[-1] == [3]


async def test_catch_up_takes_the_stale_rows_newest_first_a_pass_at_a_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(closing, "CATCH_UP_ROWS", 2)
    world.rows = {n: ledger_row(n, "") for n in (5, 1, 4, 2, 3)}
    for _ in range(3):
        await closing.catch_up(CFG, world)
        assert (closing.STATE_KEY in world.state) == (len(world.records) == 5)
    assert world.derived() == [[5, 4], [3, 2], [1]]


async def test_catch_up_logs_only_a_pass_that_derived_or_waits(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    """A record of a change the ledger no longer holds keeps the counts apart: that pass
    reads every row, finds none behind and keeps the generation, and says nothing."""
    world.rows = {1: ledger_row(1, "Fixes #11")}
    with caplog.at_level(logging.INFO, logger="loom.workers.code_pr_history"):
        await closing.catch_up(CFG, world)
        assert "1 changes derived" in caplog.text
        caplog.clear()
        world.records[_owner(9)] = Derivation(109, _at_rules(), "current")
        world.state.clear()
        assert await closing.catch_up(CFG, world) == 0
    assert world.reads[-2:] == ["versions", "records"] and closing.STATE_KEY in world.state
    assert "closing links" not in caplog.text


def _rereads(answers: Mapping[int, Any], fetched: list[int] | None = None) -> closing.Refetch:
    """A refetch that answers each change's full description from `answers` by number
    (an exception is raised), noting each read in `fetched`."""

    async def refetch(row: Mapping[str, Any]) -> str | None:
        n = int(row["pr_number"])
        if fetched is not None:
            fetched.append(n)
        if isinstance(answer := answers.get(n), Exception):
            raise answer
        return answer

    return refetch


async def test_a_cut_excerpt_is_read_again_and_the_rest_wait(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(closing, "REFETCH_PER_PASS", 1)
    world.rows = {n: ledger_row(n, CUT) for n in (1, 2)} | {3: ledger_row(3, "Fixes #30")}
    fetched: list[int] = []
    refetch = _rereads({n: f"{CUT}\nFixes #{n + 10}" for n in (1, 2)}, fetched)
    assert await closing.catch_up(CFG, world, refetch) == 2
    assert fetched == [2] and world.derived() == [[3, 2]]
    assert _closes(world.batches[0][1]) == [issue(12)]
    assert closing.STATE_KEY not in world.state  # one waits for a full description
    assert await closing.catch_up(CFG, world, refetch) == 1
    assert fetched == [2, 1] and world.derived()[-1] == [1]
    assert closing.STATE_KEY in world.state


async def test_a_forge_error_stops_the_reads_and_a_change_no_longer_merged_keeps_its_excerpt(
    world: World,
) -> None:
    world.rows = {n: ledger_row(n, CUT) for n in (1, 2, 3)}
    refetch = _rereads({2: GitHubError("rate limited"), 3: None})
    assert await closing.catch_up(CFG, world, refetch) == 1
    assert world.derived() == [[3]] and closing.STATE_KEY not in world.state


async def test_a_cut_excerpt_is_read_without_the_word_it_ends_on(world: World) -> None:
    """The ledger cuts an excerpt wherever BODY_EXCERPT_CHARS falls, inside a reference
    too: `Closes #12` cut from `Closes #12345` names no issue, whether the excerpt is all
    a pass can read or the forge no longer holds the change."""
    tail = "\nCloses #12"  # of `Closes #12345`, cut where the ledger cuts it
    world.rows = {1: ledger_row(1, f"Fixes #5\n{CUT}"[: BODY_EXCERPT_CHARS - len(tail)] + tail)}
    assert await closing.catch_up(CFG, world) == 1
    assert _closes(world.batches[-1][0]) == [issue(5)]
    assert await closing.catch_up(CFG, world, _rereads({1: None})) == 1
    assert _closes(world.batches[-1][0]) == [issue(5)]


async def test_a_spent_pass_reads_no_description_again_and_a_stopped_one_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.rows = {n: ledger_row(n, CUT) for n in (1, 2)}
    fetched: list[int] = []
    refetch = _rereads({1: f"{CUT}\nFixes #11", 2: f"{CUT}\nFixes #12"}, fetched)
    spent = iter([False, True])
    assert await closing.catch_up(CFG, world, refetch, stop=lambda: next(spent)) == 1
    assert fetched == [2] and world.derived() == [[2]]
    monkeypatch.setattr(pass_context, "stop_requested", lambda: True)
    with pytest.raises(pass_context.PassStopped):
        await closing.catch_up(CFG, world, refetch)
    assert fetched == [2, 1] and len(world.batches) == 1


async def test_cut_changes_waiting_for_a_read_leave_the_pass_to_the_others(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where descriptions are read again, a pass takes REFETCH_PER_PASS cut changes at
    most: one the forge leaves waiting keeps no room from the older changes whose excerpt
    is whole, and only the changes taken are read."""
    monkeypatch.setattr(closing, "CATCH_UP_ROWS", 3)
    monkeypatch.setattr(closing, "REFETCH_PER_PASS", 1)
    rows = {n: ledger_row(n, CUT) for n in (4, 5)} | {n: ledger_row(n, "") for n in (1, 2, 3)}
    world.rows = dict(rows)
    fetched: list[int] = []
    refetch = _rereads({n: GitHubError("rate limited") for n in (4, 5)}, fetched)
    assert await closing.catch_up(CFG, world, refetch) == 2
    assert await closing.catch_up(CFG, world, refetch) == 1
    assert world.derived() == [[3, 2], [1]] and fetched == [5, 5]
    assert [r for r in world.reads if isinstance(r, tuple)] == [
        ("bodies", [5, 3, 2]),
        ("bodies", [5, 1]),
    ]
    # with no second read every change is derived from its excerpt, newest first
    plain = World(*rows.values())
    monkeypatch.setattr(item_links_write, "assert_batch", plain.assert_batch)
    monkeypatch.setattr(item_links_read, "derivations", plain.derivations)
    monkeypatch.setattr(item_links_read, "derivation_totals", plain.derivation_totals)
    assert await closing.catch_up(CFG, plain) == 3
    assert await closing.catch_up(CFG, plain) == 2
    assert [sorted(b) for b in plain.derived()] == [[3], [4, 5], [1, 2]]


async def test_a_whole_excerpt_of_many_byte_characters_gives_its_read_to_a_cut_change(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The versions read tells a cut excerpt by its bytes. One of many-byte characters
    shorter than the cut is derived whole, and its slot among the descriptions read again
    goes to the next cut change; a cut change read past the last slot waits."""
    monkeypatch.setattr(closing, "REFETCH_PER_PASS", 2)
    wide = "é" * (BODY_EXCERPT_CHARS // 2)  # as many bytes as the cut, half the characters
    world.rows = {n: ledger_row(n, CUT) for n in (2, 3, 4)} | {
        1: ledger_row(1, "Fixes #11"),
        5: ledger_row(5, f"Fixes #15\n{wide}"),
    }
    fetched: list[int] = []
    refetch = _rereads({n: f"{CUT}\nFixes #{n + 10}" for n in (2, 3, 4)}, fetched)
    assert await closing.catch_up(CFG, world, refetch) == 4
    assert fetched == [4, 3] and world.derived() == [[5, 4, 1, 3]]
    assert _closes(world.batches[0][0]) == [issue(15)]  # from its excerpt, read whole
    assert [r for r in world.reads if isinstance(r, tuple)] == [
        ("bodies", [5, 4, 1]),
        ("bodies", [3, 2]),
    ]
    assert await closing.catch_up(CFG, world, refetch) == 1
    assert fetched == [4, 3, 2] and closing.STATE_KEY in world.state


async def test_a_change_derived_from_its_cut_excerpt_alone_is_read_again_once_it_can_be(
    world: World,
) -> None:
    """With no second read a cut change is derived from its excerpt, in a batch whose
    records say so. Such a record stands while no description can be read, the totals
    included, and is behind once one can: a link past the cut is then found."""
    world.rows = {1: ledger_row(1, f"Fixes #5\n{CUT}")}
    assert await closing.catch_up(CFG, world) == 1
    assert _closes(world.batches[0][0]) == [issue(5)] and closing.STATE_KEY in world.state
    excerpt = digest_text(pr_links.record_digests(excerpt=True))
    assert world.records[_owner(1)].digest == excerpt == f"{_at_rules()};text=excerpt"
    world.rows[2] = ledger_row(2, "Fixes #12")
    await closing.record(CFG, [world.rows[2]], {})
    world.reads.clear()
    assert await closing.catch_up(CFG, world) == 0
    assert world.reads == ["generation", "totals"]
    full = _rereads({1: f"Fixes #5\n{CUT}\nCloses #6"})
    assert await closing.catch_up(CFG, world, full) == 1
    assert _closes(world.batches[-1][0]) == [issue(5), issue(6)]
    assert world.records[_owner(1)].digest == _at_rules()
    world.reads.clear()
    assert await closing.catch_up(CFG, world, full) == 0 and world.reads == ["generation"]


async def test_a_renamed_entry_derives_from_what_its_remote_states(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger's rows may be of the repository the entry is named after: PR 1 is the
    remote's too, 2 is not, 3 is another change there, 4 has no stored text. An edit of PR 1 that
    keeps its closing line keeps its link when a rules change derives it again."""
    cfg = SimpleNamespace(**{**vars(CFG), "repo": "Original/Widgets"})
    world.rows = {
        n: ledger_row(n, text) for n, text in ((1, "Fixes #11"), (2, "Fixes #12"), (3, "Fixes #13"))
    } | {4: ledger_row(4)}
    fetched: list[int] = []
    refetch = _rereads({1: "Fixes #11", 2: None, 3: "Fixes #33", 4: "Fixes #44"}, fetched)

    def closed() -> dict[int, list[str]]:
        return {o.item.revision - 100: _closes(o) for batch in world.batches for o in batch}

    assert await closing.catch_up(cfg, world, None) == 0 and world.batches == []
    assert await closing.catch_up(cfg, world, refetch) == 4
    assert sorted(fetched) == [1, 2, 3, 4]
    assert closed() == {1: [issue(11)], 2: [], 3: [issue(33)], 4: [issue(44)]}
    assert await closing.catch_up(cfg, world, refetch) == 0 and len(fetched) == 4

    monkeypatch.setattr(pr_links, "rules_digest", lambda: "changed")
    monkeypatch.setattr(pr_links, "record_digests", lambda **_: {"rules": "changed"})
    world.batches.clear()
    edited = _rereads(
        {1: "Fixes #11\n\nAdditional notes.", 2: None, 3: "Fixes #33", 4: "Fixes #44"}
    )
    assert await closing.catch_up(cfg, world, edited) == 4
    assert closed() == {1: [issue(11)], 2: [], 3: [issue(33)], 4: [issue(44)]}


async def test_an_unchanged_ledger_is_derived_again_for_another_remote(world: World) -> None:
    """A complete pass for the repository the entry is named after does not stand for the
    one its remote names later, nor that one's for a third."""
    world.rows = {3: ledger_row(3, "Fixes #13")}
    assert await closing.catch_up(CFG, world, _rereads({3: "Fixes #13"})) == 1
    assert await closing.catch_up(CFG, world, _rereads({})) == 0
    for remote, n in (("Fork/Widgets", 33), ("Other/Widgets", 34)):
        cfg = SimpleNamespace(**{**vars(CFG), "remote_repo": remote})
        world.repository = remote
        world.batches.clear()
        assert await closing.catch_up(cfg, world, _rereads({3: f"Fixes #{n}"})) == 1
        ((stated,),) = world.batches
        assert _closes(stated) == [pr_links.issue_address(remote, n)]
        assert await closing.catch_up(cfg, world, _rereads({})) == 0


async def test_a_fork_only_pr_closes_nothing_after_switching_back_to_the_original(
    world: World,
) -> None:
    fork = SimpleNamespace(**{**vars(CFG), "remote_repo": "Fork/Widgets"})
    assert not await closing.has_remote_history(CFG, world)
    await closing.note_remote(fork, world)
    world.rows = {3: ledger_row(3, "Fixes #13")}
    verify = await closing.has_remote_history(CFG, world)
    assert verify
    assert await closing.catch_up(CFG, world, None, verify_remote=verify) == 0
    fetched: list[int] = []
    refetch = _rereads({3: None}, fetched)
    assert await closing.catch_up(CFG, world, refetch, verify_remote=verify) == 1
    ((stated,),) = world.batches
    assert fetched == [3] and _closes(stated) == []


async def test_the_mark_is_written_again_when_the_remote_is_another_fork(world: World) -> None:
    """Fails when an entry moved from one fork to another keeps the first one's mark, so
    that the first one's pull requests count as the second one's."""
    written: list[str] = []
    keep = world.set_state

    async def set_state(org: str, ns: str, key: str, value: str) -> None:
        written.append(value)
        await keep(org, ns, key, value)

    world.set_state = set_state  # type: ignore[method-assign]
    for remote in ("Fork/Widgets", "Fork/Widgets", "Other/Widgets"):
        cfg = SimpleNamespace(**{**vars(CFG), "remote_repo": remote})
        await closing.note_remote(cfg, world)
        assert await closing.has_remote_history(cfg, world)
    assert written == ["Fork/Widgets", "Other/Widgets"]


async def test_a_fork_that_comes_back_after_the_original_is_marked_again(world: World) -> None:
    """Fails when the original's pull requests, stored while the entry pointed at it, count
    as the fork's once the entry points at that fork again; or when an entry that never had
    a fork is marked."""
    fork = SimpleNamespace(**{**vars(CFG), "remote_repo": "Fork/Widgets"})
    marks: list[str] = []
    for cfg in (CFG, fork, CFG, fork):
        await closing.note_remote(cfg, world)
        marks.append(await world.get_state(CFG.org, CFG.namespace, closing.REMOTE_HISTORY))
    assert marks == ["", "Fork/Widgets", CFG.remote_repo, "Fork/Widgets"]


async def test_a_remote_written_in_other_letters_keeps_the_mark(world: World) -> None:
    """Fails when `Fork/Widgets` and `fork/widgets` are two forks, so that the second
    spelling moves the mark past the fork's own history."""
    for remote in ("Fork/Widgets", "fork/widgets"):
        cfg = SimpleNamespace(**{**vars(CFG), "remote_repo": remote})
        await closing.note_remote(cfg, world)
        assert (
            await world.get_state(CFG.org, CFG.namespace, closing.REMOTE_HISTORY) == "Fork/Widgets"
        )


async def test_a_tombstoned_row_retracts_its_links_without_a_read(world: World) -> None:
    world.rows = {1: ledger_row(1, f"Fixes #5\n{CUT}", tombstoned=True)}
    refetch = _rereads({1: AssertionError("a tombstoned change is not read again")})
    assert await closing.catch_up(CFG, world, refetch) == 1
    assert world.batches[0][0].assertions == []


async def test_a_new_rules_digest_derives_every_row_read_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rules change makes every record behind; where a description can be read again,
    the catch-up derives each change again, the cut ones from their full text."""
    world.rows = {1: ledger_row(1, "Fixes #11"), 2: ledger_row(2, CUT)}
    full = _rereads({2: f"{CUT}\nFixes #12"})
    await closing.catch_up(CFG, world, full)
    monkeypatch.setattr(pr_links, "rules_digest", lambda: "0123456789abcdef")
    assert await closing.catch_up(CFG, world, full) == 2
    assert world.derived() == [[2, 1], [2, 1]]
    assert _closes(world.batches[-1][0]) == [issue(12)]


async def test_with_no_second_read_a_rules_change_keeps_only_a_cut_changes_links(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no way to read a description again, a rules change derives again a change
    whose excerpt is its whole description, while a change whose excerpt was cut keeps the
    links it was derived with at its version: deriving it from the excerpt would retract
    the link `record` found past the cut. The records under the new digest miss the cut
    change, so the rows are read one by one, and then the generation is kept."""
    world.rows = {1: ledger_row(1, CUT), 2: ledger_row(2, "Fixes #13")}
    await closing.record(CFG, list(world.rows.values()), {1: f"{CUT}\nFixes #12"})
    monkeypatch.setattr(pr_links, "rules_digest", lambda: "0123456789abcdef")
    world.reads.clear()
    assert await closing.catch_up(CFG, world) == 1
    assert world.reads == ["generation", "totals", "versions", "records", ("bodies", [2])]
    assert world.derived()[-1] == [2] and closing.STATE_KEY in world.state
    assert _closes(world.batches[0][0]) == [issue(12)]  # the cut change's, from `record`
    world.reads.clear()
    assert await closing.catch_up(CFG, world) == 0 and world.reads == ["generation"]
    # once the description can be read again, the cut change is behind the new rules
    assert await closing.catch_up(CFG, world, _rereads({1: f"{CUT}\nFixes #14"})) == 1
    assert _closes(world.batches[-1][0]) == [issue(14)]
    # a row rewritten since is derived from what the ledger holds
    world.rows[1] = ledger_row(1, "Fixes #13", version=900)
    assert await closing.catch_up(CFG, world) == 1
    assert _closes(world.batches[-1][0]) == [issue(13)]


@pytest.mark.parametrize("name", ["", "widgets"])
async def test_an_entry_with_no_owner_name_is_skipped(world: World, name: str) -> None:
    cfg = SimpleNamespace(org=ORG, namespace=NS, repo=name, remote_repo=name, label="local")
    world.rows = {7: ledger_row(7, "Fixes #3")}
    assert await closing.catch_up(cfg, world) == 0 and world.reads == []


# ---- the batch's derivation records -----------------------------------------------------


def _asserted(n: int, body: str, revision: int) -> Asserted:
    change = pr_links.change_address(REPO, n)
    refs = pr_links.closing_refs(body, repository=REPO)
    item = ItemRef(ORG, NS, _owner(n), revision, pr_links.CODE_SOURCE_KEY)
    links = pr_links.assertions(change, refs, repository=REPO, author="ada")
    return Asserted(item, links, content_sha256=sha256_text(body))


async def _batch(*owned: Asserted) -> None:
    await item_links_write.assert_batch(
        owned,
        writer=pr_links.CLOSING_WRITER,
        asserters=pr_links.ASSERTER_CLASS,
        record_digests={pr_links.CLOSING_CLASS: pr_links.rules_digest()},
    )


async def test_a_batch_records_each_owner_after_its_rows(links: Store) -> None:
    await _batch(_asserted(7, "Closes #12", 107), _asserted(8, "No reference.", 108))
    assert [table for table, _ in links.calls] == ["links", "records"]
    records = {r["source_uri"]: r for r in links.newest_records().values()}
    assert set(records) == {_owner(7), _owner(8)}
    seven = records[_owner(7)]
    assert seven["source_name"] == pr_links.CODE_SOURCE_KEY and seven["revision"] == 107
    assert seven["content_sha256"] == sha256_text("Closes #12")
    assert seven["profile_digest"] == digest_text({"closing": pr_links.rules_digest()})
    assert seven["state"] == "current" and seven["links_written"] == 1
    assert seven["actor"] == pr_links.CLOSING_WRITER.actor
    assert records[_owner(8)]["state"] == "current"  # it held no row to retract
    live = [r for r in links.newest_links().values() if not r["removed"]]
    assert [(r["owner_uri"], r["authority"]) for r in live] == [(_owner(7), "strong")]
    # stating nothing retracts the rows and records the owner retracted
    await _batch(_asserted(7, "No reference.", 109))
    assert links.newest_records()[(ORG, NS, _owner(7))]["state"] == "retracted"
    assert not [r for r in links.newest_links().values() if not r["removed"]]


async def test_a_failed_record_leaves_the_owner_for_the_next_catch_up(
    links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record follows the rows: when it fails the owner stays behind, and the next
    catch-up derives it again, which writes no link row and lands the record."""

    async def derivations(org: str, ns: str, prefix: str) -> dict[str, Derivation]:
        return {
            r["source_uri"]: Derivation(r["revision"], r["profile_digest"], r["state"])
            for r in links.newest_records().values()
            if r["source_uri"].startswith(prefix)
        }

    async def counted(org: str, ns: str, prefix: str, digests: Any) -> tuple[int, int]:
        return totals(await derivations(org, ns, prefix), digests)

    monkeypatch.setattr(item_links_read, "derivations", derivations)
    monkeypatch.setattr(item_links_read, "derivation_totals", counted)
    ledger = World(ledger_row(7, "Closes #12"))
    links.fail = {"records": 1}
    with pytest.raises(ConnectionError):
        await closing.catch_up(CFG, ledger)
    assert links.records == [] and closing.STATE_KEY not in ledger.state
    written = len(links.links)
    assert await closing.catch_up(CFG, ledger) == 1
    assert len(links.links) == written and closing.STATE_KEY in ledger.state
    assert links.newest_records()[(ORG, NS, _owner(7))]["revision"] == 107


# Who stored a document at a change's owner: an import or an earlier build, with or
# without a source's tag, or a source's sync, whose row the wave would derive
# (`item_links_write.written_by_source`) but for the owner.
_STORED_BY = [("ops@example.com", ()), ("ops@example.com", ("source:docs",))]
_STORED_BY += [(SYNC_WORKER_ACTOR, ("source:docs",))]


def _at_owner(owner: str, actor: str, tags: tuple[str, ...]) -> DocumentRow:
    row = labelled(doc(owner, namespace=NS, actor=actor, tags=tags), 9, REMOVAL)
    assert item_links_write.written_by_source(row) is (actor == SYNC_WORKER_ACTOR)
    return row


def _aliases(links: Store, owner: str) -> list[int]:
    """Whether each lookup alias the owner holds is removed, newest version of each."""
    return [a["removed"] for a in links.newest_aliases().values() if a["owner_uri"] == owner]


@pytest.mark.parametrize(("actor", "tags"), _STORED_BY)
async def test_a_document_at_a_changes_owner_leaves_its_links_and_record(
    links: Store, actor: str, tags: tuple[str, ...]
) -> None:
    """A document stored at a change's owner: its failed wave, its write and its deletion
    leave the change's closing links and derivation record as the code plane wrote them,
    so its closure needs no catch-up pass to come back; the document's own lookup alias
    comes and goes."""
    await _batch(_asserted(7, "Closes #12", 107))
    owner = _owner(7)
    record, closes = links.newest_records()[(ORG, NS, owner)], links.live(owner, NS)
    row = _at_owner(owner, actor, tags)
    links.fail = {"aliases": 1}
    await item_links_write.on_wave([stored(row)])
    await item_links_write.on_wave([stored(row)])
    assert _aliases(links, owner) == [0]
    await item_links_write.on_wave([deleted(row)])
    assert links.newest_records()[(ORG, NS, owner)] == record
    assert links.live(owner, NS) == closes and len(closes) == 1
    assert _aliases(links, owner) == [1]


@pytest.mark.parametrize(("actor", "tags"), _STORED_BY)
async def test_a_catch_up_wave_over_a_document_at_a_changes_owner_leaves_its_rows(
    links: Store, monkeypatch: pytest.MonkeyPatch, actor: str, tags: tuple[str, ...]
) -> None:
    """A catch-up wave (`catch_up_wave`, which a source's turn and the org's alias walk
    run) over a document at a change's owner: a failed wave of it marks no record
    `pending`, a live one takes its lookup alias and a deleted one loses it, and the
    change's links and record stay as the code plane wrote them."""
    await _batch(_asserted(7, "Closes #12", 107))
    owner = _owner(7)
    record, closes = links.newest_records()[(ORG, NS, owner)], links.live(owner, NS)
    heads = [_at_owner(owner, actor, tags)]

    @contextlib.asynccontextmanager
    async def claimed(*_: Any, **__: Any) -> AsyncIterator[bool]:
        yield True

    async def read(*_: Any, **__: Any) -> list[DocumentRow]:
        return heads

    monkeypatch.setattr(item_links_write, "claim_sources", claimed)
    monkeypatch.setattr(item_links_write.documents_store, "get_many_by_uris", read)
    links.fail = {"aliases": 1}
    with pytest.raises(ConnectionError):
        await item_links_write.catch_up_wave(ORG, NS, [owner])
    assert await item_links_write.catch_up_wave(ORG, NS, [owner]) == 1
    assert _aliases(links, owner) == [0]
    heads[0] = heads[0].model_copy(update={"superseded_at": heads[0].ingested_at})
    assert await item_links_write.catch_up_wave(ORG, NS, [owner]) == 0
    assert links.newest_records()[(ORG, NS, owner)] == record
    assert links.live(owner, NS) == closes and len(closes) == 1
    assert _aliases(links, owner) == [1]


# ---- readers ----------------------------------------------------------------------------


def _end(other: str) -> OwnedEnd:
    return OwnedEnd(_owner(7), pr_links.asserter(1), other, Authority.STRONG, {}, 107)


@pytest.fixture
def ends(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The namespace's repository, the code plane's own ends and a source's links, each
    read recorded."""
    seen: dict[str, Any] = {"owned": [], "readable": [], "own": {}, "theirs": {}}
    entry = SimpleNamespace(remote_repo=REPO)
    monkeypatch.setattr(closing, "repo_for_namespace", lambda org, ns: entry)

    async def owned_ends(org: str, ns: str, at: list[str], **kw: Any) -> dict[str, Any]:
        seen["owned"].append((at, kw))
        return {a: seen["own"].get(a, []) for a in at}

    async def readable(
        org: str, ns: str, at: Sequence[str], direction: str, scopes: closing.LinkScopes
    ) -> dict[str, Any]:
        seen["readable"].append((list(at), direction))
        return {a: [(e, ()) for e in seen["theirs"][a]] for a in at if a in seen["theirs"]}

    monkeypatch.setattr(item_links_read, "owned_ends", owned_ends)
    monkeypatch.setattr(closing, "_readable", readable)
    return seen


async def test_closing_changes_unions_the_own_and_a_sources_strong_links(ends: dict) -> None:
    ends["own"] = {issue(12): [_end(pr_links.change_address(REPO, 7))]}
    ends["theirs"] = {
        issue(12): [
            pr_links.change_address(REPO, 9),
            pr_links.change_address("other/repo", 8),
            issue(4),
        ]
    }
    assert await closing.closing_changes(ORG, NS, [12, 13, 12, 0]) == {12: [7, 9], 13: []}
    ((at, kw),) = ends["owned"]
    assert at == [issue(12), issue(13)]
    assert kw == {
        "relation": "fixes",
        "direction": "in",
        "asserters": pr_links.ASSERTER_CLASS,
        "authority": Authority.STRONG,
    }
    assert ends["readable"] == [([issue(12), issue(13)], "in")]


async def test_closed_issues_reads_the_changes_outward(ends: dict) -> None:
    change = pr_links.change_address(REPO, 7)
    ends["own"] = {change: [_end(issue(12)), _end(pr_links.issue_address("other/repo", 3))]}
    assert await closing.closed_issues(ORG, NS, [7]) == {7: [12]}
    ((at, kw),) = ends["owned"]
    assert at == [change] and kw["direction"] == "out"
    assert ends["readable"] == [([change], "out")]


@pytest.mark.parametrize("entry", [None, SimpleNamespace(remote_repo="widgets")])
async def test_a_namespace_with_no_owner_named_repository_reads_nothing(
    ends: dict, monkeypatch: pytest.MonkeyPatch, entry: Any
) -> None:
    monkeypatch.setattr(closing, "repo_for_namespace", lambda org, ns: entry)
    assert await closing.closed_issues(ORG, NS, [7]) == {7: []}
    assert ends["owned"] == [] and ends["readable"] == []


async def test_the_own_links_and_a_sources_are_read_together(
    ends: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither read waits for the other: the code plane's own ends are read while a
    source's links are."""
    started = asyncio.Event()

    async def readable(org: str, ns: str, at: Sequence[str], *_: Any) -> dict[str, Any]:
        started.set()
        return {}

    async def owned_ends(org: str, ns: str, at: list[str], **kw: Any) -> dict[str, Any]:
        await asyncio.wait_for(started.wait(), 5)
        return {}

    monkeypatch.setattr(closing, "_readable", readable)
    monkeypatch.setattr(item_links_read, "owned_ends", owned_ends)
    assert await closing.closing_changes(ORG, NS, [12]) == {12: []}


async def test_attach_sets_each_rows_issues_and_a_failed_read_sets_none(
    ends: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    ends["own"] = {pr_links.change_address(REPO, 7): [_end(issue(12))]}
    rows = [{"pr_number": 7, "linked_issues": [99]}, {"pr_number": 8}]
    await closing.attach(ORG, NS, rows)
    assert [r["linked_issues"] for r in rows] == [[12], []]

    async def broken(*a: Any, **k: Any) -> Any:
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(item_links_read, "owned_ends", broken)
    with degradations.scoped():
        await closing.attach(ORG, NS, rows)
        notes = degradations.current()
    assert [r["linked_issues"] for r in rows] == [[], []]
    assert any("closure_dropped" in n for n in notes)


async def test_a_closure_a_sources_link_adds_to_is_kept_out_of_every_cache(
    ends: dict,
) -> None:
    """The code plane's own links are the same for every reader of the namespace, a
    source's only for the callers who read it: a source's link that adds a number keeps
    what the request builds out of every cache, and one that repeats the own links or
    names another repository's change does not."""
    seven = pr_links.change_address(REPO, 7)
    ends["own"] = {issue(12): [_end(seven)]}
    ends["theirs"] = {issue(12): [seven, pr_links.change_address("other/repo", 9)]}
    with degradations.unit():
        assert await closing.closing_changes(ORG, NS, [12]) == {12: [7]}
        assert degradations.keepable()
    ends["theirs"] = {issue(12): [pr_links.change_address(REPO, 9)]}
    with degradations.unit():
        assert await closing.closing_changes(ORG, NS, [12]) == {12: [7, 9]}
        assert not degradations.keepable()


async def test_a_worker_reads_no_sources_links() -> None:
    """With no caller there is no scope to read a source's links in."""
    assert await closing._readable(ORG, NS, [issue(12)], "in", closing.LinkScopes()) == {}


async def test_a_callers_read_of_a_sources_links_fails_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def gate(migration: int) -> bool:
        return True

    async def broken(org: str, ns: str) -> Any:
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(closing, "fleet_at_cached", gate)
    monkeypatch.setattr(item_links_read, "scope_for", broken)
    set_current_auth(_reader())
    try:
        with degradations.scoped():
            got = await closing._readable(ORG, NS, [issue(12)], "in", closing.LinkScopes())
            notes = degradations.current()
    finally:
        set_current_auth(None)
    assert got == {} and any("closing_links_dropped" in n for n in notes)


async def test_one_link_scopes_reads_the_callers_scope_once_for_a_requests_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The closure reads of a request under one `LinkScopes` read the caller's scope of a
    source's links once, on the first read; a read with none reads its own."""
    scope = LinkScope(ORG, (NS,), 0, None, (), None, StrongOnly(frozenset()))  # type: ignore[arg-type]
    asked: list[str] = []

    async def gate(migration: int) -> bool:
        return True

    async def scope_for(org: str, ns: str) -> LinkScope:
        asked.append(ns)
        return scope

    async def relations(org: str, ns: str) -> Any:
        return SimpleNamespace(derived_names=())

    async def none_keyed(scope: LinkScope, refs: Sequence[Any]) -> list[Any]:
        return []

    async def owned_ends(org: str, ns: str, at: list[str], **kw: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(closing, "fleet_at_cached", gate)
    monkeypatch.setattr(
        closing, "repo_for_namespace", lambda org, ns: SimpleNamespace(remote_repo=REPO)
    )
    monkeypatch.setattr(closing, "load_relations", relations)
    monkeypatch.setattr(item_links_read, "scope_for", scope_for)
    monkeypatch.setattr(item_links_read, "address_keys", none_keyed)
    monkeypatch.setattr(item_links_read, "owned_ends", owned_ends)
    set_current_auth(_reader())
    try:
        scopes = closing.LinkScopes()
        await closing.closing_changes(ORG, NS, [12], scopes=scopes)
        await closing.attach(ORG, NS, [{"pr_number": 7}], scopes=scopes)
        assert asked == [NS]
        await closing.closed_issues(ORG, NS, [7])
    finally:
        set_current_auth(None)
    assert asked == [NS, NS]


@pytest.mark.parametrize("downgraded", [StrongOnly(frozenset()), EVERY_EXTRACTOR])
async def test_the_audit_index_serves_a_sources_extractor_as_a_lead_and_the_own_rows_stand(
    downgraded: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a code namespace that lists no extractor version as strong (no knowledge source
    there, or a serving index the reader cannot read), the code plane's own rows still
    close the issue: `owned_ends` reads them at their stored authority. A source
    extractor's strong `fixes` row is read only under the one authority rule of the
    reader's scope, which serves it as a lead, so the strong read leaves it out, while a
    field's strong row counts. The read runs its seeds in batches of the traverse cap."""
    scope = LinkScope(ORG, (NS,), 0, None, (), None, downgraded)  # type: ignore[arg-type]
    calls: list[tuple[list[Any], Any, Any]] = []
    stored = {  # asserter -> the change whose strong `fixes` row it states
        "extractor:repos/closing_references@1": 9,
        "field:closes": 11,
    }

    async def gate(migration: int) -> bool:
        return True

    async def scope_for(org: str, ns: str) -> LinkScope:
        return scope

    async def relations(org: str, ns: str) -> Any:
        return SimpleNamespace(derived_names=())

    async def address_keys(scope: LinkScope, refs: Sequence[Any]) -> list[Any]:
        return [dataclasses.replace(r, keys=(i + 1,)) for i, r in enumerate(refs)]

    async def node_links(
        scope: LinkScope, seeds: Sequence[Any], pairs: Any, terms: Any, want: int, **kw: Any
    ) -> dict[Any, Any]:
        calls.append((list(seeds), pairs, terms))
        # the stored rule: an extractor's row is a lead unless the scope lists its version
        strong = {pair[1] for pair in getattr(scope.downgraded, "pairs", ()) if pair[0] == NS}
        served = [
            SimpleNamespace(other_address=pr_links.change_address(REPO, n), owners=())
            for asserter, n in stored.items()
            if not asserter.startswith("extractor:") or asserter in strong
        ]
        return {
            s: SimpleNamespace(links=served if s.address == issue(12) else [], owner_rows={})
            for s in seeds
        }

    async def owned_ends(org: str, ns: str, at: list[str], **kw: Any) -> dict[str, Any]:
        assert "scope" not in kw and kw["authority"] is Authority.STRONG
        return {a: [_end(pr_links.change_address(REPO, 7))] if a == issue(12) else [] for a in at}

    monkeypatch.setattr(closing, "fleet_at_cached", gate)
    monkeypatch.setattr(
        closing, "repo_for_namespace", lambda org, ns: SimpleNamespace(remote_repo=REPO)
    )
    monkeypatch.setattr(closing, "load_relations", relations)
    monkeypatch.setattr(item_links_read, "scope_for", scope_for)
    monkeypatch.setattr(item_links_read, "address_keys", address_keys)
    monkeypatch.setattr(item_links_read, "node_links", node_links)
    monkeypatch.setattr(item_links_read, "owned_ends", owned_ends)
    monkeypatch.setattr(closing.settings, "knowledge_links_traverse_max_seeds", 2)
    set_current_auth(_reader())
    try:
        got = await closing.closing_changes(ORG, NS, [12, 13, 14])
    finally:
        set_current_auth(None)
    assert got == {12: [7, 11], 13: [], 14: []}
    assert [len(seeds) for seeds, _, _ in calls] == [2, 1]
    for _, pairs, terms in calls:
        assert pairs == (("fixes", "in"),)
        assert terms == authority_terms(scope, "strong")
        assert "startsWith(asserter, 'extractor:')" in terms.where


async def test_a_closure_notes_the_rows_of_the_source_links_that_add_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a closure a labelled document's link adds a change to notes no row on the
    run's record of the caller's reads: the caller is served change 9 from that document,
    and a write drawn from the answer carries no label. A labelled document's link to the
    change the code plane's own link already names adds nothing and is noted nowhere."""
    shadow = naming.shadow_of("pub")
    adds, repeats = 7, 8  # the label sets of the two documents, both readable
    source = LinkWorld(shadows={shadow: (adds, repeats)})
    source.doc("docs/x.md", ns=shadow, label_set_id=adds)
    source.doc("docs/y.md", ns=shadow, label_set_id=repeats)
    for owner, n in (("docs/x.md", 9), ("docs/y.md", 7)):
        source.link(owner, pr_links.change_address(REPO, n), issue(12), ns=shadow, relation="fixes")
    source.install(monkeypatch)

    async def gate(migration: int) -> bool:
        return True

    async def owned_ends(org: str, ns: str, at: list[str], **kw: Any) -> dict[str, Any]:
        return {a: [_end(pr_links.change_address(REPO, 7))] if a == issue(12) else [] for a in at}

    monkeypatch.setattr(closing, "fleet_at_cached", gate)
    monkeypatch.setattr(closing, "load_relations", source.load_relations)
    monkeypatch.setattr(
        closing, "repo_for_namespace", lambda org, ns: SimpleNamespace(remote_repo=REPO)
    )
    monkeypatch.setattr(item_links_read, "owned_ends", owned_ends)
    set_current_auth(_reader())
    try:
        with request_work.collect_served() as served:
            got = await closing.closing_changes(ORG, NS, [12])
    finally:
        set_current_auth(None)
    assert got == {12: [7, 9]}
    assert served.label_sets == {(shadow, adds)}


async def test_an_item_at_the_issue_s_address_the_reader_may_not_read_adds_no_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the keys of an issue a closure reads take the aliases of an item stored
    at its address that the reader may not read: its self-alias adds a key to the read,
    so a readable `fixes` link toward that alias adds change 9 to the issue's closure only
    while that item asserts it. The same item, readable, adds it."""
    moved = f"{issue(12)}-moved"
    source = LinkWorld(reach={"pub", NS})
    source.doc("docs/x.md")
    source.link("docs/x.md", pr_links.change_address(REPO, 9), moved, relation="fixes")
    source.install(monkeypatch)

    async def gate(migration: int) -> bool:
        return True

    async def owned_ends(org: str, ns: str, at: list[str], **kw: Any) -> dict[str, Any]:
        return {a: [] for a in at}

    monkeypatch.setattr(closing, "fleet_at_cached", gate)
    monkeypatch.setattr(closing, "load_relations", source.load_relations)
    monkeypatch.setattr(
        closing, "repo_for_namespace", lambda org, ns: SimpleNamespace(remote_repo=REPO)
    )
    monkeypatch.setattr(item_links_read, "owned_ends", owned_ends)

    async def closed() -> dict[int, list[int]]:
        set_current_auth(_reader())
        try:
            return await closing.closing_changes(ORG, NS, [12])
        finally:
            set_current_auth(None)

    missing = await closed()
    source.doc(issue(12), ns=NS)
    source.withheld.add((NS, issue(12)))
    source.alias(moved, issue(12), ns=NS, reason="moved")

    assert await closed() == missing == {12: []}
    source.withheld.clear()
    assert await closed() == {12: [9]}


class _CountedRepo(_SearchRepo):
    """The PR plane's and the index's reads of a code search, each one statement of the
    request's own: its summary folds into the request (`request_work.note_ch_summary`)."""

    sent = 0

    def __getattribute__(self, name: str) -> Any:
        attr = super().__getattribute__(name)
        if name.startswith("_") or not inspect.iscoroutinefunction(attr):
            return attr

        async def read(*args: Any, **kw: Any) -> Any:
            _CountedRepo.sent += 1
            request_work.note_ch_summary(dict(_STATEMENT))
            return await attr(*args, **kw)

        return read


# One statement's summary, as a read of the search's own sends it.
_STATEMENT = {"read_rows": 3, "read_bytes": 1000, "elapsed_ns": 10**6}


def _noted(read: Any) -> Any:
    """`read`, each call one statement whose rows and bytes grow with the rows it answers."""

    async def call(*args: Any, **kw: Any) -> Any:
        got = await read(*args, **kw)
        request_work.note_ch_summary(
            {"read_rows": len(got), "read_bytes": 5000 * len(got), "elapsed_ns": 10**6}
        )
        return got

    return call


@pytest.mark.usefixtures("scalar_code_repo")
async def test_a_history_search_counts_its_own_reads_and_none_of_its_closing_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the closing read behind `code.search`'s history route counts in the
    request, or when the request's own reads stop counting: links of documents the caller
    may not read, beside the readable one that closes issue 117585, send the closing
    read more pages, and the request's `Server-Timing` and ledger figures are still those
    of the search's own reads, the code plane's closing ends among them."""
    from server.code.app import search as cs
    from server.observability.event_args import request_work_columns
    from server.settings import settings
    from server.transport.http import server_timing_header

    source = LinkWorld()
    source.doc("docs/x.md")
    source.link("docs/x.md", pr_links.change_address(REPO, 117600), issue(117585), relation="fixes")
    source.install(monkeypatch)
    monkeypatch.setattr(item_links_read.store, "end_rows", _noted(source.end_rows))
    monkeypatch.setattr(item_links_read.documents, "head_columns", _noted(source.head_columns))
    noted_aliases = _noted(source.owned_alias_addresses)

    async def aliases(org: str, owners: Any, **kw: Any) -> Any:
        # The store sends no statement for no item.
        read = noted_aliases if owners else source.owned_alias_addresses
        return await read(org, owners, **kw)

    monkeypatch.setattr(item_links_read.store, "owned_alias_addresses", aliases)

    async def gate(migration: int) -> bool:
        return True

    async def owned_ends(org: str, ns: str, at: list[str], **kw: Any) -> dict[str, Any]:
        _CountedRepo.sent += 1
        request_work.note_ch_summary(dict(_STATEMENT))
        return {}

    monkeypatch.setattr(closing, "fleet_at_cached", gate)
    monkeypatch.setattr(closing, "load_relations", source.load_relations)
    monkeypatch.setattr(
        closing, "repo_for_namespace", lambda org, ns: SimpleNamespace(remote_repo=REPO)
    )
    monkeypatch.setattr(item_links_read, "owned_ends", owned_ends)
    monkeypatch.setattr(closing, "_LINKS_READ", 1)
    for name, value in {
        "knowledge_links_hub_degree": 1,
        "code_fusion_signals": False,
        "code_search_pr_leg": "off",
        "code_search_history_route": "number",
        "code_search_history_max_prs": 3,
        "code_search_history_anchor_max_files": 5,
    }.items():
        monkeypatch.setattr(settings, name, value)

    async def searched() -> tuple[list[int], str, dict[str, str], int, int]:
        pages, _CountedRepo.sent = len(source.pages), 0
        set_current_auth(_reader())
        try:
            with request_work.http_owner({}):
                bag = request_work.begin()
                res = await cs.search(
                    _CountedRepo(),
                    ORG,
                    NS,
                    query="what fixed issue 117585",
                    top_k=3,
                    token_budget=3000,
                    embedder=_Embedder(),
                )
                header = server_timing_header(9, 8, narrowed=False)
        finally:
            set_current_auth(None)
        prs = [p["pr_number"] for p in res.history["prs"]]
        return prs, header, request_work_columns(bag), _CountedRepo.sent, len(source.pages) - pages

    await searched()  # fills the search's own caches, which the later searches then read
    readable = await searched()
    for i in range(4):
        hidden = f"docs/h{i}.md"
        source.doc(hidden)
        source.withheld.add(("pub", hidden))
        source.link(
            hidden, pr_links.change_address(REPO, 117700 + i), issue(117585), relation="fixes"
        )
    refused = await searched()
    assert readable[0] == [117600]
    sent = readable[3]
    assert readable[1] == (
        f'app;dur=9, handler;dur=8, ch;dur={float(sent):.1f};desc="{sent} statements, {sent} kB"'
    )
    assert readable[2]["out_ch_statements"] == str(sent)
    assert refused[4] > readable[4]
    assert refused[:4] == readable[:4]
