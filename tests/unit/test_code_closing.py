"""The code plane's closing links (`server.code.app.closing`): written beside the ledger
rows the sync inserts, derived again by each pass for the rows with no current record,
and read back as the changes that close an issue and the issues a change closes.

A defect these fail on: a write that reads the capped excerpt where the sync held the
full description, writes as another writer or at the change's own address, or fails the
sync; a catch-up that writes before the gate opens, reads the ledger again when it has
not moved, derives a row whose record is current, misses a row another build wrote, a
tombstone or a new rule, derives a capped description from its excerpt where the forge
could serve it, keeps its mark with rows left, or writes the link rows again to land a
record a failed write left behind; a read that takes another writer's rows, a lead,
another repository's change or a source's link the caller cannot read, that reads a
source's links with no caller, or that fails the answer instead of noting it partial."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.clients.github import GitHubError, RateLimited
from server.code.app import closing
from server.code.domain import pr_links
from server.code.domain.pr_lexemes import BODY_EXCERPT_CHARS
from server.code.store.index.pr_history import PrVersion
from server.knowledge.app import item_links_read, item_links_write
from server.knowledge.domain.item_links import Authority
from server.knowledge.domain.source_profile import digest_text
from server.knowledge.store import item_links as item_links_store
from server.observability import degradations
from tests.fixtures.links.link_world import LinkWorld
from tests.unit.test_item_links_write import NS, ORG, Store
from tests.unit.test_item_links_write import links as links  # the fixture

REPO = "acme/widgets"
ISSUE = "github://acme/widgets/issues/{}"
CHANGE = "github://acme/widgets/pull/{}"
PAST_THE_CUT = "x" * BODY_EXCERPT_CHARS + "\nFixes #40"


def _cfg(pr_source: str = "github", namespace: str = NS) -> Any:
    return SimpleNamespace(org=ORG, namespace=namespace, repo=REPO, label=REPO, pr_source=pr_source)


def _row(n: int, body: str = "", *, version: int = 100, tombstoned: bool = False) -> dict:
    return {
        "pr_number": n,
        "version": version,
        "body_excerpt": body[:BODY_EXCERPT_CHARS],
        "author": "dev",
        "tombstoned_at": "2026-12-01 00:00:00" if tombstoned else None,
    }


class Ledger:
    """A namespace's ledger rows by number, its entry state, and the reads asked of it."""

    def __init__(self, *rows: dict[str, Any]) -> None:
        self.rows = {int(r["pr_number"]): r for r in rows}
        self.state: dict[str, str] = {}
        self.reads: list[Any] = []

    def put(self, row: dict[str, Any]) -> None:
        self.rows[int(row["pr_number"])] = row

    async def pr_history_generation(self, org: str, ns: str) -> tuple[int, int]:
        self.reads.append("generation")
        return len(self.rows), sum(int(r["version"]) for r in self.rows.values())

    async def get_state(self, org: str, ns: str, key: str) -> str | None:
        return self.state.get(key)

    async def set_state(self, org: str, ns: str, key: str, value: str) -> None:
        self.state[key] = value

    async def pr_versions(self, org: str, ns: str) -> list[PrVersion]:
        self.reads.append("versions")
        return [
            PrVersion(n, int(r["version"]), r["tombstoned_at"] is not None)
            for n, r in sorted(self.rows.items())
        ]

    async def bodies_for(self, org: str, ns: str, numbers: list[int]) -> dict[int, Any]:
        self.reads.append(("bodies", list(numbers)))
        return {n: dict(self.rows[n]) for n in numbers if n in self.rows}


class Forge:
    """The full descriptions a forge serves by number; `fail` the error each read
    raises instead."""

    def __init__(self, bodies: Mapping[int, str], fail: Mapping[int, Exception] = {}) -> None:
        self.bodies, self.fail = dict(bodies), dict(fail)
        self.asked: list[int] = []

    async def __call__(self, cfg: Any, number: int) -> Any:
        self.asked.append(number)
        if number in self.fail:
            raise self.fail[number]
        return SimpleNamespace(body=self.bodies[number]) if number in self.bodies else None


@pytest.fixture
def store(links: Store, monkeypatch: pytest.MonkeyPatch) -> Store:
    """The in-memory link store with an open gate, its records read by prefix."""

    async def by_prefix(org: str, namespace: str, prefix: str, **_: Any) -> list[dict]:
        return [
            r
            for r in links.newest_records().values()
            if (r["org"], r["namespace"]) == (org, namespace) and r["source_uri"].startswith(prefix)
        ]

    monkeypatch.setattr(item_links_store, "derivations_by_prefix", by_prefix)
    return links


def _live(links: Store) -> dict[str, list[str]]:
    """owner -> the `to` ends of its live `fixes` rows."""
    out: dict[str, list[str]] = {}
    for r in links.newest_links().values():
        if not r["removed"] and r["relation"] == "fixes":
            out.setdefault(r["owner_uri"], []).append(r["to_address"])
    return {k: sorted(v) for k, v in out.items()}


def _owner(n: int) -> str:
    return pr_links.owner_of(CHANGE.format(n))


# ---- the write beside the ledger ----


async def test_record_reads_the_full_descriptions_as_the_closing_writer(store: Store) -> None:
    rows = [_row(5, PAST_THE_CUT), _row(6, "Fixes #12\nFixes other/project#3")]
    await closing.record(_cfg(), rows, {5: PAST_THE_CUT})

    assert _live(store) == {
        _owner(5): [ISSUE.format(40)],
        _owner(6): [ISSUE.format(12), "github://other/project/issues/3"],
    }
    links = list(store.newest_links().values())
    assert {(r["actor"], r["source_class"]) for r in links} == {
        ("worker:code-pr-closing", "derived")
    }
    assert {r["asserter"] for r in links} == {pr_links.asserter()}
    strong = {r["to_address"]: (r["authority"], r["authority_rule"]) for r in links}
    assert strong[ISSUE.format(12)] == ("strong", pr_links.TRUST_RULE)
    assert strong["github://other/project/issues/3"] == ("lead", "")
    records = {r["source_uri"]: r for r in store.newest_records().values()}
    assert sorted(records) == [_owner(5), _owner(6)]
    assert {r["source_name"] for r in records.values()} == {pr_links.CODE_SOURCE_KEY}
    assert {r["revision"] for r in records.values()} == {100}
    assert {r["profile_digest"] for r in records.values()} == {
        digest_text({pr_links.DIGEST_CLASS: pr_links.rules_digest()})
    }
    assert {r["state"] for r in records.values()} == {"current"}
    # The rows come before the records: a write cut between them leaves no record.
    assert [table for table, _ in store.calls] == ["links", "records"]


async def test_a_record_that_fails_logs_and_leaves_the_sync_standing(
    store: Store, caplog: pytest.LogCaptureFixture
) -> None:
    store.fail["links"] = 1
    with caplog.at_level(logging.WARNING, logger="server.code.app.closing"):
        await closing.record(_cfg(), [_row(5, "Fixes #12")], {})
    assert _live(store) == {}
    assert "deferred: ConnectionError" in caplog.text and "Fixes" not in caplog.text


async def test_before_the_gate_record_and_catch_up_write_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(item_links_write, "links_open", closed)
    ledger = Ledger(_row(5, "Fixes #12"))
    await closing.record(_cfg(), list(ledger.rows.values()), {})
    assert await closing.catch_up(_cfg(), ledger, Forge({})) == 0
    assert (store.calls, ledger.reads, ledger.state) == ([], [], {})


# ---- the catch-up ----


async def test_catch_up_derives_the_rows_without_a_record_once(store: Store) -> None:
    ledger = Ledger(_row(5, "Fixes #12"), _row(6, "Adds a test fixture #13"))
    await closing.record(_cfg(), [ledger.rows[5]], {})
    ledger.put(_row(7, "Closes #14"))  # written by a build that writes no links

    assert await closing.catch_up(_cfg(), ledger, Forge({})) == 2
    assert ledger.reads == ["generation", "versions", ("bodies", [6, 7])]
    assert _live(store) == {_owner(5): [ISSUE.format(12)], _owner(7): [ISSUE.format(14)]}
    assert store.newest_records()[(ORG, NS, _owner(6))]["state"] == "retracted"
    assert closing.STATE_KEY in ledger.state

    # An unchanged ledger costs the one aggregate read.
    ledger.reads.clear()
    assert await closing.catch_up(_cfg(), ledger, Forge({})) == 0
    assert ledger.reads == ["generation"]


async def test_a_tombstone_or_a_new_version_derives_the_row_again(store: Store) -> None:
    ledger = Ledger(_row(5, "Fixes #12"), _row(6, "Fixes #13"))
    await closing.catch_up(_cfg(), ledger, Forge({}))
    ledger.put(_row(5, "Fixes #12", version=200, tombstoned=True))
    ledger.put(_row(6, "Fixes #15", version=200))

    assert await closing.catch_up(_cfg(), ledger, Forge({})) == 2
    assert _live(store) == {_owner(6): [ISSUE.format(15)]}
    records = store.newest_records()
    assert records[(ORG, NS, _owner(5))]["state"] == "retracted"
    assert records[(ORG, NS, _owner(5))]["revision"] == 200


async def test_a_new_rule_derives_every_row_again(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger(_row(5, "Fixes #12"), _row(6, "Fixes #13"))
    await closing.catch_up(_cfg(), ledger, Forge({}))
    monkeypatch.setattr(pr_links, "rules_digest", lambda: "0123456789abcdef")
    ledger.reads.clear()

    assert await closing.catch_up(_cfg(), ledger, Forge({})) == 2
    assert ("bodies", [5, 6]) in ledger.reads
    assert {r["profile_digest"] for r in store.newest_records().values()} == {
        digest_text({pr_links.DIGEST_CLASS: "0123456789abcdef"})
    }


async def test_a_pass_takes_its_share_in_number_order_and_keeps_no_mark_with_rows_left(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(closing, "CATCH_UP_ROWS", 2)
    ledger = Ledger(*(_row(n, f"Fixes #{n + 10}") for n in (9, 5, 7)))

    assert await closing.catch_up(_cfg(), ledger, Forge({})) == 2
    assert sorted(_live(store)) == [_owner(5), _owner(7)] and ledger.state == {}
    assert await closing.catch_up(_cfg(), ledger, Forge({})) == 1
    assert sorted(_live(store)) == [_owner(5), _owner(7), _owner(9)]
    assert closing.STATE_KEY in ledger.state


async def test_a_capped_description_is_read_again_from_the_forge(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(closing, "REFETCH_PER_PASS", 1)
    ledger = Ledger(_row(5, PAST_THE_CUT), _row(6, PAST_THE_CUT), _row(7, "Fixes #12"))
    forge = Forge({5: PAST_THE_CUT, 6: PAST_THE_CUT.replace("#40", "#41")})

    assert await closing.catch_up(_cfg(), ledger, forge) == 2
    assert forge.asked == [5]
    # 6 waits for its full description: no record, and no mark.
    assert _live(store) == {_owner(5): [ISSUE.format(40)], _owner(7): [ISSUE.format(12)]}
    assert ledger.state == {}
    assert await closing.catch_up(_cfg(), ledger, forge) == 1
    assert forge.asked == [5, 6] and _live(store)[_owner(6)] == [ISSUE.format(41)]
    assert closing.STATE_KEY in ledger.state


async def test_a_rate_limit_leaves_the_rest_waiting_and_an_error_reads_the_excerpt(
    store: Store,
) -> None:
    ledger = Ledger(_row(5, PAST_THE_CUT), _row(6, PAST_THE_CUT), _row(7, PAST_THE_CUT))
    forge = Forge({}, fail={5: GitHubError("GET -> 404"), 6: RateLimited("429")})

    assert await closing.catch_up(_cfg(), ledger, forge) == 1
    assert forge.asked == [5, 6]
    # The excerpt holds nothing past its cut: 5 is derived from it and links nothing.
    assert store.newest_records()[(ORG, NS, _owner(5))]["state"] == "retracted"
    assert (ORG, NS, _owner(6)) not in store.newest_records()
    assert ledger.state == {}


async def test_a_git_entry_reads_its_excerpts(store: Store) -> None:
    ledger = Ledger(_row(5, PAST_THE_CUT))
    forge = Forge({5: PAST_THE_CUT})
    assert await closing.catch_up(_cfg("git"), ledger, forge) == 1
    assert forge.asked == [] and closing.STATE_KEY in ledger.state


async def test_a_record_a_failed_write_left_behind_lands_with_no_link_written_again(
    store: Store,
) -> None:
    ledger = Ledger(_row(5, "Fixes #12"))
    store.fail["records"] = 1
    with pytest.raises(ConnectionError):
        await closing.catch_up(_cfg(), ledger, Forge({}))
    assert _live(store) == {_owner(5): [ISSUE.format(12)]} and store.newest_records() == {}

    mark = len(store.calls)
    assert await closing.catch_up(_cfg(), ledger, Forge({})) == 1
    assert [table for table, _ in store.calls[mark:]] == ["records"]
    assert closing.STATE_KEY in ledger.state


# ---- the reads ----


class Owned:
    """`item_links_read.owned_ends` over rows `(end, other end, authority)`, keeping the
    arguments of each call."""

    def __init__(self, *rows: tuple[str, str, str]) -> None:
        self.rows = rows
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self, org: str, ns: str, ends: Sequence[str], **kw: Any
    ) -> dict[str, list[item_links_read.OwnedEnd]]:
        self.calls.append({"org": org, "ns": ns, "ends": list(ends), **kw})
        out: dict[str, list[item_links_read.OwnedEnd]] = {e: [] for e in ends}
        for end, other, authority in self.rows:
            if end in out and (kw.get("authority") in (None, Authority(authority))):
                out[end].append(
                    item_links_read.OwnedEnd(
                        "code:closing/x", pr_links.asserter(), other, Authority(authority), {}, 1
                    )
                )
        return out


CODE_NS, SOURCE_NS, HIDDEN_NS = "code-widgets", "gh", "gh-private"


@pytest.fixture
def entry(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    cfg = _cfg(namespace=CODE_NS)
    monkeypatch.setattr(
        closing,
        "repo_for_namespace",
        lambda org, ns: cfg if (org, ns) == (ORG, CODE_NS) else None,
    )
    return cfg


async def test_the_changes_that_close_an_issue_are_the_namespaces_strong_links(
    entry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    owned = Owned(
        (ISSUE.format(12), CHANGE.format(5), "strong"),
        (ISSUE.format(12), CHANGE.format(3), "strong"),
        (ISSUE.format(12), "github://other/project/pull/4", "strong"),
        (ISSUE.format(13), CHANGE.format(6), "lead"),
    )
    monkeypatch.setattr(item_links_read, "owned_ends", owned)

    assert await closing.closing_changes(ORG, CODE_NS, [12, 13, 0]) == {12: [3, 5]}
    (call,) = owned.calls
    assert call["ends"] == [ISSUE.format(12), ISSUE.format(13)]
    assert (call["relation"], call["direction"]) == ("fixes", "in")
    assert (call["asserters"], call["authority"]) == (pr_links.ASSERTER_CLASS, Authority.STRONG)
    assert await closing.closing_changes(ORG, "elsewhere", [12]) == {}

    owned.rows = ((CHANGE.format(5), ISSUE.format(12), "strong"),)
    assert await closing.closed_issues(ORG, CODE_NS, [5, 6]) == {5: [12]}
    assert owned.calls[-1]["direction"] == "out"


@pytest.fixture
def world(entry: Any, monkeypatch: pytest.MonkeyPatch) -> LinkWorld:
    """A caller who reads the code namespace and a `github` source's namespace, and a
    source namespace it cannot read; no link of the code namespace's own."""
    w = LinkWorld(reach={CODE_NS, SOURCE_NS})
    w.install(monkeypatch)
    monkeypatch.setattr(closing, "load_relations", w.load_relations)
    monkeypatch.setattr(closing, "current_auth", lambda: SimpleNamespace(subject="ana"))
    monkeypatch.setattr(item_links_read, "owned_ends", Owned())
    for ns in (SOURCE_NS, HIDDEN_NS):
        for n in (7, 8, 9):
            w.doc(CHANGE.format(n), ns=ns)
        w.doc("github://other/project/pull/7", ns=ns)
    return w


def _fixes(w: LinkWorld, ns: str, change: str, issue: str, **kw: Any) -> None:
    w.link(change, change, issue, ns=ns, relation="fixes", **kw)


async def test_a_caller_also_reads_the_strong_links_of_the_sources_it_reads(
    world: LinkWorld,
) -> None:
    _fixes(world, SOURCE_NS, CHANGE.format(7), ISSUE.format(12))
    _fixes(world, SOURCE_NS, CHANGE.format(8), ISSUE.format(12), authority="lead")
    _fixes(world, SOURCE_NS, "github://other/project/pull/7", ISSUE.format(12))
    _fixes(world, HIDDEN_NS, CHANGE.format(9), ISSUE.format(12))

    assert await closing.closing_changes(ORG, CODE_NS, [12], as_caller=True) == {12: [7]}
    assert await closing.closed_issues(ORG, CODE_NS, [7, 9], as_caller=True) == {7: [12]}
    # An answer kept for every caller of the namespace, a worker, a git or Forgejo entry:
    # the namespace's own links alone.
    assert await closing.closing_changes(ORG, CODE_NS, [12]) == {}
    world_entry = closing.repo_for_namespace(ORG, CODE_NS)
    world_entry.pr_source = "forgejo"
    assert await closing.closing_changes(ORG, CODE_NS, [12], as_caller=True) == {}


async def test_with_no_caller_no_source_link_is_read(
    world: LinkWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fixes(world, SOURCE_NS, CHANGE.format(7), ISSUE.format(12))
    monkeypatch.setattr(closing, "current_auth", lambda: None)

    async def refused(*_: Any, **__: Any) -> Any:
        raise AssertionError("a source's links read with no caller")

    monkeypatch.setattr(item_links_read, "node_links", refused)
    assert await closing.closing_changes(ORG, CODE_NS, [12], as_caller=True) == {}


async def test_attach_sets_each_rows_issues_and_a_failed_read_notes_the_answer_partial(
    entry: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        item_links_read, "owned_ends", Owned((CHANGE.format(5), ISSUE.format(12), "strong"))
    )
    rows = [{"pr_number": 5, "linked_issues": [99]}, {"pr_number": 6, "linked_issues": [98]}]
    assert await closing.attach(ORG, CODE_NS, rows) is rows
    assert [r["linked_issues"] for r in rows] == [[12], []]

    async def down(*_: Any, **__: Any) -> Any:
        raise ConnectionError("link store down")

    monkeypatch.setattr(item_links_read, "owned_ends", down)
    with degradations.scoped():
        await closing.attach(ORG, CODE_NS, rows)
        notes = degradations.current()
    assert [r["linked_issues"] for r in rows] == [[], []]
    assert any("code_index: closing_links_unread" in n for n in notes), notes
