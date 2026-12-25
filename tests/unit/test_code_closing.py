"""code/app/closing.py: the closing links a sync writes beside the ledger rows, the
catch-up that derives every change whose record is behind, the derivation records a
batch writes after its rows, and the readers that give closure from links."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.clients.github import GitHubError
from server.code.app import closing
from server.code.domain import pr_links
from server.code.domain.pr_lexemes import BODY_EXCERPT_CHARS
from server.code.store.index.pr_history import PrVersion
from server.core.hashing import sha256_text
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.app.item_links_read import Derivation, OwnedEnd
from server.knowledge.app.item_links_write import Asserted
from server.knowledge.domain.item_links import Authority, ItemRef
from server.knowledge.domain.source_profile import digest_text
from server.observability import degradations
from server.operations.base import Role
from tests.unit.test_item_links_write import Store
from tests.unit.test_item_links_write import links as links  # the fixture

ORG, NS = "acme", "code-widgets"
REPO = "Acme/Widgets"
CFG = SimpleNamespace(org=ORG, namespace=NS, repo=REPO, label="acme/widgets")
CUT = "x" * BODY_EXCERPT_CHARS  # an excerpt cut where the ledger cuts it


def _owner(n: int) -> str:
    return pr_links.owner_of(pr_links.change_address(REPO, n))


def _row(n: int, excerpt: str = "", *, version: int = 0, tombstoned: bool = False) -> dict:
    return {
        "pr_number": n,
        "version": version or 100 + n,
        "body_excerpt": excerpt,
        "author": "ada",
        "tombstoned_at": "2026-12-01 00:00:00" if tombstoned else None,
    }


def _closes(owned: Asserted) -> list[str]:
    return [a.to_address for a in owned.assertions]


def _issue(n: int) -> str:
    return pr_links.issue_address(REPO, n)


async def _opened() -> bool:
    return True


async def _closed() -> bool:
    return False


class World:
    """The ledger reads and state `catch_up` makes, and the link writer as far as it
    keeps each owner's record: a batch records every owner it wrote unless `fail`."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.rows = {int(r["pr_number"]): r for r in rows}
        self.state: dict[str, str] = {}
        self.records: dict[str, Derivation] = {}
        self.batches: list[list[Asserted]] = []
        self.reads: list[Any] = []
        self.fail = False

    async def pr_history_generation(self, org: str, ns: str) -> tuple[int, int]:
        self.reads.append("generation")
        return len(self.rows), sum(int(r["version"]) for r in self.rows.values())

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str) -> None:
        self.state[key] = value

    async def pr_versions(self, org: str, ns: str) -> list[PrVersion]:
        self.reads.append("versions")
        return [
            PrVersion(n, int(r["version"]), r["tombstoned_at"] is not None)
            for n, r in sorted(self.rows.items())
        ]

    async def bodies_for(self, org: str, ns: str, numbers: Sequence[int]) -> dict[int, Any]:
        self.reads.append(("bodies", list(numbers)))
        return {n: self.rows[n] for n in numbers if n in self.rows}

    async def derivations(self, org: str, ns: str, prefix: str) -> dict[str, Derivation]:
        assert prefix == pr_links.change_prefix(REPO)
        return {k: d for k, d in self.records.items() if k.startswith(prefix)}

    async def assert_batch(
        self,
        owned: Sequence[Asserted],
        *,
        writer: Any,
        asserters: Any,
        record_digests: Mapping[str, str],
    ) -> None:
        self.batches.append(list(owned))
        if self.fail:
            raise ConnectionError("store unavailable")
        for o in owned:
            self.records[o.item.owner_uri] = Derivation(
                o.item.revision, digest_text(record_digests), "current"
            )

    def derived(self) -> list[list[int]]:
        """The changes of each batch, by number."""
        prefix = len(pr_links.change_prefix(REPO))
        return [[int(o.item.owner_uri[prefix:]) for o in b] for b in self.batches]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    monkeypatch.setattr(item_links_write, "links_open", _opened)
    monkeypatch.setattr(item_links_write, "assert_batch", w.assert_batch)
    monkeypatch.setattr(item_links_read, "derivations", w.derivations)
    return w


# ---- record ---------------------------------------------------------------------------


async def test_record_asserts_the_rows_from_their_full_descriptions_in_one_batch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    async def batch(owned: Sequence[Asserted], **kw: Any) -> None:
        calls.append({"owned": list(owned), **kw})

    monkeypatch.setattr(item_links_write, "assert_batch", batch)
    full = f"{CUT}\nCloses #12"
    await closing.record(CFG, [_row(7, CUT), _row(8, "Fixes #3")], {7: full})
    (call,) = calls
    seven, eight = call["owned"]
    assert seven.item == ItemRef(ORG, NS, _owner(7), 107, "code.closing")
    assert _closes(seven) == [_issue(12)] and seven.content_sha256 == sha256_text(full)
    # a row with no body fetched is read from its excerpt
    assert _closes(eight) == [_issue(3)] and eight.content_sha256 == sha256_text("Fixes #3")
    assert call["writer"] == pr_links.CLOSING_WRITER
    assert call["asserters"] == pr_links.ASSERTER_CLASS
    assert call["record_digests"] == {"closing": pr_links.rules_digest()}


async def test_record_never_fails_the_ledger_write(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.fail = True
    with caplog.at_level(logging.WARNING, logger="loom.workers.code_pr_history"):
        await closing.record(CFG, [_row(7, "Fixes #3")], {})
    assert world.derived() == [[7]] and "deferred: ConnectionError" in caplog.text


async def test_record_before_the_gate_writes_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(item_links_write, "links_open", _closed)
    await closing.record(CFG, [_row(7, "Fixes #3")], {})
    assert world.batches == []


# ---- catch_up -------------------------------------------------------------------------


async def test_catch_up_before_the_gate_reads_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(item_links_write, "links_open", _closed)
    world.rows = {7: _row(7, "Fixes #3")}
    assert await closing.catch_up(CFG, world) == 0
    assert world.reads == [] and world.batches == []


async def test_catch_up_derives_the_rows_with_no_record_then_reads_one_aggregate(
    world: World,
) -> None:
    """A row an older build wrote has no record: it is derived. Once every row is current
    the ledger's generation is kept, and an unchanged ledger costs one aggregate read."""
    world.rows = {n: _row(n, f"Fixes #{n + 10}") for n in (1, 2)}
    assert await closing.catch_up(CFG, world) == 2
    assert world.derived() == [[1, 2]]
    assert [_closes(o) for o in world.batches[0]] == [[_issue(11)], [_issue(12)]]
    world.reads.clear()
    assert await closing.catch_up(CFG, world) == 0
    assert world.reads == ["generation"] and len(world.batches) == 1
    # a rewritten row moves the generation: it alone is derived again
    world.rows[2] = _row(2, "Fixes #20", version=900)
    assert await closing.catch_up(CFG, world) == 1
    assert world.derived()[-1] == [2] and _closes(world.batches[-1][0]) == [_issue(20)]


async def test_catch_up_takes_the_stale_rows_in_number_order_a_pass_at_a_time(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(closing, "CATCH_UP_ROWS", 2)
    world.rows = {n: _row(n, "") for n in (5, 1, 4, 2, 3)}
    for _ in range(3):
        await closing.catch_up(CFG, world)
        assert (closing.STATE_KEY in world.state) == (len(world.records) == 5)
    assert world.derived() == [[1, 2], [3, 4], [5]]


async def test_a_cut_excerpt_is_read_again_and_the_rest_wait(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(closing, "REFETCH_PER_PASS", 1)
    world.rows = {n: _row(n, CUT) for n in (1, 2)} | {3: _row(3, "Fixes #30")}
    fetched: list[int] = []

    async def refetch(n: int) -> Any:
        fetched.append(n)
        return SimpleNamespace(body=f"{CUT}\nFixes #{n + 10}")

    assert await closing.catch_up(CFG, world, refetch) == 2
    assert fetched == [1] and world.derived() == [[1, 3]]
    assert _closes(world.batches[0][0]) == [_issue(11)]
    assert closing.STATE_KEY not in world.state  # one waits for a full description
    assert await closing.catch_up(CFG, world, refetch) == 1
    assert fetched == [1, 2] and world.derived()[-1] == [2]
    assert closing.STATE_KEY in world.state


async def test_a_forge_error_stops_the_reads_and_a_change_no_longer_merged_keeps_its_excerpt(
    world: World,
) -> None:
    world.rows = {n: _row(n, CUT) for n in (1, 2, 3)}
    answers: dict[int, Any] = {1: None, 2: GitHubError("rate limited")}

    async def refetch(n: int) -> Any:
        if isinstance(answers.get(n), Exception):
            raise answers[n]
        return answers.get(n)

    assert await closing.catch_up(CFG, world, refetch) == 1
    assert world.derived() == [[1]] and closing.STATE_KEY not in world.state


async def test_an_entry_with_no_forge_reads_its_excerpts(world: World) -> None:
    world.rows = {1: _row(1, f"Fixes #5\n{CUT}")}
    assert await closing.catch_up(CFG, world) == 1
    assert _closes(world.batches[0][0]) == [_issue(5)] and closing.STATE_KEY in world.state


async def test_a_tombstoned_row_retracts_its_links_without_a_read(world: World) -> None:
    world.rows = {1: _row(1, f"Fixes #5\n{CUT}", tombstoned=True)}

    async def refetch(n: int) -> Any:
        raise AssertionError("a tombstoned change is not read again")

    assert await closing.catch_up(CFG, world, refetch) == 1
    assert world.batches[0][0].assertions == []


async def test_a_new_rules_digest_derives_every_row_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.rows = {n: _row(n, "") for n in (1, 2)}
    await closing.catch_up(CFG, world)
    monkeypatch.setattr(pr_links, "rules_digest", lambda: "0123456789abcdef")
    assert await closing.catch_up(CFG, world) == 2
    assert world.derived() == [[1, 2], [1, 2]]


async def test_an_entry_with_no_repository_name_is_skipped(world: World) -> None:
    cfg = SimpleNamespace(org=ORG, namespace=NS, repo="", label="local")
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

    monkeypatch.setattr(item_links_read, "derivations", derivations)
    ledger = World(_row(7, "Closes #12"))
    links.fail = {"records": 1}
    with pytest.raises(ConnectionError):
        await closing.catch_up(CFG, ledger)
    assert links.records == [] and closing.STATE_KEY not in ledger.state
    written = len(links.links)
    assert await closing.catch_up(CFG, ledger) == 1
    assert len(links.links) == written and closing.STATE_KEY in ledger.state
    assert links.newest_records()[(ORG, NS, _owner(7))]["revision"] == 107


# ---- readers ----------------------------------------------------------------------------


def _end(other: str) -> OwnedEnd:
    return OwnedEnd(_owner(7), pr_links.asserter(1), other, Authority.STRONG, {}, 107)


@pytest.fixture
def ends(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The namespace's repository, the code plane's own ends and a source's links, each
    read recorded."""
    seen: dict[str, Any] = {"owned": [], "readable": [], "own": {}, "theirs": {}}
    entry = SimpleNamespace(repo=REPO)
    monkeypatch.setattr(closing, "repo_for_namespace", lambda org, ns: entry)

    async def owned_ends(org: str, ns: str, at: list[str], **kw: Any) -> dict[str, Any]:
        seen["owned"].append((at, kw))
        return {a: seen["own"].get(a, []) for a in at}

    async def readable(org: str, ns: str, at: Sequence[str], pairs: Any) -> dict[str, Any]:
        seen["readable"].append((list(at), pairs))
        return {a: seen["theirs"][a] for a in at if a in seen["theirs"]}

    monkeypatch.setattr(item_links_read, "owned_ends", owned_ends)
    monkeypatch.setattr(closing, "_readable", readable)
    return seen


async def test_closing_changes_unions_the_own_and_a_sources_strong_links(ends: dict) -> None:
    ends["own"] = {_issue(12): [_end(pr_links.change_address(REPO, 7))]}
    ends["theirs"] = {
        _issue(12): [
            pr_links.change_address(REPO, 9),
            pr_links.change_address("other/repo", 8),
            _issue(4),
        ]
    }
    assert await closing.closing_changes(ORG, NS, [12, 13, 12, 0]) == {12: [7, 9], 13: []}
    ((at, kw),) = ends["owned"]
    assert at == [_issue(12), _issue(13)]
    assert kw == {
        "relation": "fixes",
        "direction": "in",
        "asserters": pr_links.ASSERTER_CLASS,
        "authority": Authority.STRONG,
    }
    assert ends["readable"] == [([_issue(12), _issue(13)], (("fixes", "in"),))]


async def test_closed_issues_reads_the_changes_outward(ends: dict) -> None:
    change = pr_links.change_address(REPO, 7)
    ends["own"] = {change: [_end(_issue(12)), _end(pr_links.issue_address("other/repo", 3))]}
    assert await closing.closed_issues(ORG, NS, [7]) == {7: [12]}
    ((at, kw),) = ends["owned"]
    assert at == [change] and kw["direction"] == "out"
    assert ends["readable"] == [([change], (("fixes", "out"),))]


async def test_a_namespace_with_no_repository_reads_nothing(
    ends: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(closing, "repo_for_namespace", lambda org, ns: None)
    assert await closing.closed_issues(ORG, NS, [7]) == {7: []}
    assert ends["owned"] == [] and ends["readable"] == []


async def test_attach_sets_each_rows_issues_and_a_failed_read_sets_none(
    ends: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    ends["own"] = {pr_links.change_address(REPO, 7): [_end(_issue(12))]}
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


async def test_a_worker_reads_no_sources_links() -> None:
    """With no caller there is no reach to read a source's links by."""
    assert await closing._readable(ORG, NS, [_issue(12)], (("fixes", "in"),)) == {}


async def test_a_callers_read_of_a_sources_links_fails_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def gate(migration: int) -> bool:
        return True

    async def broken(org: str, ns: str) -> Any:
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(closing, "fleet_at_cached", gate)
    monkeypatch.setattr(item_links_read, "scope_for", broken)
    set_current_auth(
        AuthInfo(
            subject="ada",
            org=ORG,
            namespaces=(NS,),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        with degradations.scoped():
            got = await closing._readable(ORG, NS, [_issue(12)], (("fixes", "in"),))
            notes = degradations.current()
    finally:
        set_current_auth(None)
    assert got == {} and any("closing_links_dropped" in n for n in notes)
