"""The reads that serve out-of-date memories (`server.memory.app.event_ref_reads`):
`guidance_event_flags` flags the rows a read serves and names a teammate's writer only
with sign-in, `marked_memories` gates on what the caller may read before any item is read
and keeps `marks()` and `where` ahead of its limit, `events_of` serves memory.get's refs,
and the
coverage `memory.health` and validate's skip cause read never names a repository the
caller may not read. Fake ref store, mirror and head reads over a real code registry; the
reads under labels run on clickhouse-local, where `memory.health`'s `staleness` answers
alike with and without a memory the caller's labels hide."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import authz
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.app import memory_links
from server.code.app.event_coverage import event_coverage
from server.code.domain.event_coverage import OutOfDateGap, coverage_for
from server.code.domain.index import repos
from server.code.domain.index.remote import repo_tag
from server.code.domain.index.repos import set_registry_repos
from server.core import label_scope
from server.core.label_scope import LabelScope
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_admin import MemoryHealthInput
from server.memory.app import event_ref_reads as reads
from server.memory.app.code_link_reads import head_of, memory_inputs
from server.memory.app.health import handle_memory_health
from server.memory.domain import request_repo
from server.memory.domain.event_refs import phrase
from server.memory.store import code_links as link_store
from server.memory.store import event_refs as store
from server.memory.store import operator_edges
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.event_ref_fakes import MARKED_HEAD_KEYS, marked_head, repo_entry

WIDGETS = "https://github.com/acme/widgets.git"
GEARS = "https://github.com/acme/gears.git"
SECRET = "https://git.example.internal/acme/secret.git"
WIDGETS_TAG, GEARS_TAG, SECRET_TAG = repo_tag(WIDGETS), repo_tag(GEARS), repo_tag(SECRET)
UNINDEXED_TAG = repo_tag("https://github.com/acme/elsewhere.git")
OPENED = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
WRITTEN = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
MERGED = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)


def _day(day: int) -> datetime:
    """A day of December 2026, after the memories were written."""
    return datetime(2026, 12, day, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _registry(monkeypatch: pytest.MonkeyPatch):
    """Three indexed repositories of org `o`: widgets and gears on GitHub, and a
    restricted one on an internal forge with no PR source. Checks run in full."""
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    monkeypatch.setattr(settings, "code_gh_items_enabled", True)
    monkeypatch.setattr(settings, "memory_code_links_enabled", True)
    set_registry_repos(
        [
            repo_entry(WIDGETS, "code-widgets", "acme/widgets"),
            repo_entry(GEARS, "code-gears", "acme/gears"),
            repo_entry(
                SECRET,
                "code-secret",
                "git.example.internal/acme/secret",
                classification="restricted",
            ),
        ],
        frozenset(),
    )
    yield
    set_registry_repos([], frozenset())


def _grants(monkeypatch: pytest.MonkeyPatch, reach: dict[str, bool | None]) -> None:
    """What the caller may read: `reach[namespace]`, True for any other."""

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        return reach.get(namespace, True)

    monkeypatch.setattr(authz, "row_reach", row_reach)


class Mirror:
    """The PR-history mirror: trunk -> number -> its rows, and trunk -> branch -> its
    newest merged PR; every read is recorded."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        by_trunk: dict[str, dict[int, list[dict]]] | None = None,
        branches: dict[str, dict[str, dict]] | None = None,
    ) -> None:
        self.by_trunk = by_trunk or {}
        self.branches = branches or {}
        self.reads: list[tuple[str, list[int]]] = []
        self.branch_reads: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(memory_links, "item_states", self.item_states)
        monkeypatch.setattr(memory_links, "branch_states", self.branch_states)

    async def item_states(self, org: str, ns: str, numbers: list[int]) -> dict[int, list[dict]]:
        self.reads.append((ns, numbers))
        held = self.by_trunk.get(ns, {})
        return {n: held[n] for n in numbers if n in held}

    async def branch_states(self, org: str, ns: str, names: list[str]) -> dict[str, dict]:
        self.branch_reads.append((ns, names))
        held = self.branches.get(ns, {})
        return {n: held[n] for n in names if n in held}


def _merged(at: datetime = MERGED, opened: datetime = OPENED) -> list[dict[str, Any]]:
    return [
        {
            "src": "gh",
            "is_pr": True,
            "state": "closed",
            "state_reason": "",
            "title": "Auth refactor",
            "opened_at": opened,
            "closed_at": at,
            "merged_at": at,
        }
    ]


def _open() -> list[dict[str, Any]]:
    return [
        {
            "src": "gh",
            "is_pr": False,
            "state": "open",
            "state_reason": "",
            "title": "Flaky login",
            "opened_at": OPENED,
            "closed_at": None,
            "merged_at": None,
        }
    ]


def _ref(
    head: dict[str, Any], ref: str, *, cns: str = "code-widgets", **fields: Any
) -> dict[str, Any]:
    """A live ref of `head` in `cns`, cued and made from the head as it is now."""
    return (
        store.ref_row(
            org="o",
            namespace=head["namespace"],
            memory_id=head["mid"],
            agent=head["agent"],
            user_id=head["user_id"],
            session_id=head["session_id"],
            memory_key=head["memory_key"],
            code_namespace=cns,
            ref=ref,
            cue="in_progress",
            cue_version=1,
            inputs_hash=memory_inputs(head, "code-widgets"),
            written_at=WRITTEN,
        )
        | fields
    )


def _head(n: int, **fields: Any) -> dict[str, Any]:
    """Memory `n`, tagged with the widgets repository."""
    return marked_head(
        f"Auth refactor {n} in progress, waiting on PR #{n}.",
        mid=f"00000000-0000-0000-0000-00000000000{n}",
        memory_key=f"project/status/{n}",
        tags=[WIDGETS_TAG],
        **fields,
    )


class Refs:
    """The namespaces' cued refs and their heads, as the ref store and the head read
    answer, each namespace read kept to the repositories it binds, and the code namespaces
    namespace `personal` names besides (`named`); each names read and head page read is
    recorded."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        refs: list[dict[str, Any]],
        heads: list[dict[str, Any]],
        named: list[str] = (),
    ) -> None:
        self.refs, self.heads, self.named = refs, heads, list(named)
        self.pages: list[int] = []
        self.named_reads: list[str] = []
        monkeypatch.setattr(store, "cued_in_namespace", self.cued_in_namespace)
        monkeypatch.setattr(store, "cued_for_memories", self.cued_for_memories)
        monkeypatch.setattr(store, "refs_for_memories", self.refs_for_memories)
        monkeypatch.setattr(store, "repositories_named", self.repositories_named)
        monkeypatch.setattr(link_store, "heads_by_identity", self.heads_by_identity)

    async def cued_in_namespace(
        self, org: str, ns: str, *, readable: Sequence[str], **kw: Any
    ) -> list[dict[str, Any]]:
        rows = [
            r
            for r in self.refs
            if r["namespace"] == ns and r["cue"] and r["code_namespace"] in readable
        ]
        if kw.get("keys"):
            rows = [r for r in rows if r["memory_key"] in kw["keys"]]
        return rows[: kw["limit"]]

    async def refs_for_memories(
        self, org: str, keys: list[link_store.StoredAt]
    ) -> list[dict[str, Any]]:
        return [r for r in self.refs if link_store.stored_at(r) in keys]

    async def cued_for_memories(
        self, org: str, keys: list[tuple[str, str]]
    ) -> list[dict[str, Any]]:
        rows = [r for r in self.refs if (r["namespace"], r["memory_id"]) in keys]
        return [r for r in rows if r["cue"] and not r["code_namespace"].startswith("repo:")]

    async def repositories_named(
        self,
        org: str,
        ns: str,
        *,
        scope: Any,
        trunks: Sequence[str],
        tags: Sequence[str],
        others: int,
    ) -> list[str]:
        self.named_reads.append(ns)
        names = {str(r["code_namespace"]) for r in self.refs if r["namespace"] == ns}
        names |= set(self.named) if ns == "personal" else set()
        indexed = sorted(n for n in names if n in trunks or n in tags)
        unindexed = sorted(n for n in names if n.startswith("repo:") and n not in tags)
        return indexed + unindexed[:others]

    async def heads_by_identity(
        self, org: str, memories: list[tuple], *, scope: Any
    ) -> list[dict[str, Any]]:
        self.pages.append(len(memories))
        return [h for h in self.heads if link_store.stored_at(h) in memories]


async def _marked(**kw: Any) -> tuple[list[reads.Marked], bool]:
    """`marked_memories` of namespace `personal`, over the trunks the caller may read."""
    reach = await reads.trunk_reach("o", ["personal"])
    return await reads.marked_memories("o", "personal", readable=reach.readable, **kw)


async def _coverage(repo_tag: str = "") -> list[tuple[str, Any]]:
    """The coverage list of namespace `personal`, over the caller's reach."""
    reach = await reads.trunk_reach("o", ["personal"], repo_tag=repo_tag)
    return reads._coverage_tags("personal", reach, repo_tag=repo_tag)


async def _skip_cause() -> str:
    """Validate's skip cause for namespace `personal`, over the caller's reach."""
    return await reads.event_stale_skip_cause(
        "o", "personal", await reads.trunk_reach("o", ["personal"])
    )


# --- marked_memories ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unreadable_repositories_are_dropped_before_any_item_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mine, theirs = _head(1), _head(2)
    Refs(monkeypatch, [_ref(mine, "1"), _ref(theirs, "2", cns="code-secret")], [mine, theirs])
    mirror = Mirror(monkeypatch, {"code-widgets": {1: _merged()}, "code-secret": {2: _merged()}})
    _grants(monkeypatch, {"code-secret": False})

    marked, more = await _marked()

    assert [(m.head["mid"], m.flag.ref, m.flag.state) for m in marked] == [
        (mine["mid"], "#1", "merged")
    ]
    assert more is False
    assert mirror.reads == [("code-widgets", [1])]  # the restricted trunk is never read


@pytest.mark.asyncio
async def test_kept_memories_do_not_crowd_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A memory kept after its event and one `where` refuses are passed over before the
    limit: they would otherwise hold its places for good, since neither changes a ref."""
    kept = _head(1)
    kept |= {"verified_by": "human:ana", "verified_sha256": kept["sha"], "verified_at": _day(8)}
    refused, marked_a, marked_b = _head(2, actor="human:bob"), _head(3), _head(4)
    heads = [kept, refused, marked_a, marked_b]
    Refs(monkeypatch, [_ref(h, str(n)) for n, h in enumerate(heads, 1)], heads)
    events = {1: _day(7), 2: _day(6), 3: _day(5), 4: _day(4)}
    Mirror(monkeypatch, {"code-widgets": {n: _merged(at) for n, at in events.items()}})

    def own(head: Any) -> bool:
        return head["actor"] == "human:ana"

    first, more = await _marked(limit=1, where=own)
    assert [m.head["mid"] for m in first] == [marked_a["mid"]] and more is True
    every, more = await _marked(limit=5, where=own)
    assert [m.head["mid"] for m in every] == [marked_a["mid"], marked_b["mid"]] and more is False
    assert [m.flag.at for m in every] == [_day(5), _day(4)]


@pytest.mark.asyncio
async def test_heads_are_read_a_page_at_a_time_until_the_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heads = [_head(n) for n in range(1, 6)]
    refs = Refs(monkeypatch, [_ref(h, str(n)) for n, h in enumerate(heads, 1)], heads[2:])
    Mirror(monkeypatch, {"code-widgets": {n: _merged(_day(9 - n)) for n in range(1, 6)}})
    monkeypatch.setattr(reads, "_MARKED_PAGE", 2)

    marked, more = await _marked(limit=1)

    # memories 1 and 2 are gone: their page marks none, the next page finds memory 3
    assert [m.head["mid"] for m in marked] == [heads[2]["mid"]] and more is True
    assert refs.pages == [2, 2]


@pytest.mark.asyncio
async def test_a_full_ref_read_makes_the_count_a_lower_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heads = [_head(1), _head(2)]
    Refs(monkeypatch, [_ref(h, str(n)) for n, h in enumerate(heads, 1)], heads)
    Mirror(monkeypatch, {"code-widgets": {1: _merged(), 2: _merged()}})
    monkeypatch.setattr(reads, "_NAMESPACE_REFS", 2)

    marked, more = await _marked()

    assert len(marked) == 2 and more is True


@pytest.mark.asyncio
async def test_a_mark_needs_the_current_text_an_event_after_the_write_and_no_keep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rewritten, early, reopened, duplicate = _head(1), _head(2), _head(3), _head(4)
    heads = [rewritten, early, reopened, duplicate]
    refs = [
        _ref(rewritten, "1", inputs_hash="made-from-older-text"),
        _ref(early, "2"),
        _ref(reopened, "3"),
        _ref(duplicate, "4"),
    ]
    Refs(monkeypatch, refs, heads)
    closed_as_duplicate = _merged()[0] | {
        "is_pr": False,
        "merged_at": None,
        "state_reason": "duplicate",
    }
    merged_before = _merged(datetime(2026, 11, 30, tzinfo=UTC))  # before the memory's text
    Mirror(
        monkeypatch,
        {"code-widgets": {1: _merged(), 2: merged_before, 3: _open(), 4: [closed_as_duplicate]}},
    )

    marked, _ = await _marked()

    assert marked == []


# --- guidance_event_flags: the flag each read serves -------------------------------------


def _served(head: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """`head` as a read serves it: a search's head read, a listing or a for_file row."""
    return {
        "memory_id": head["mid"],
        "namespace": head["namespace"],
        "user_id": head["user_id"],
        "tags": head["tags"],
        "files": head["files"],
        "content_sha256": head["sha"],
        "status": "active",
        "tombstoned_at": None,
        "verified_by": "",
        "verified_sha256": "",
        "verified_at": None,
        "actor": head["actor"],
    } | fields


@pytest.mark.asyncio
async def test_guidance_flags_only_rows_an_event_makes_out_of_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marked, still_open, rewritten, secret = _head(1), _head(2), _head(3), _head(4)
    secret["tags"] = [SECRET_TAG]
    kept = _head(5)
    refs = [
        _ref(marked, "1"),
        _ref(still_open, "2"),
        _ref(rewritten, "3", inputs_hash="made-from-older-text"),
        _ref(secret, "4", cns="code-secret", inputs_hash=memory_inputs(secret, "code-secret")),
        _ref(kept, "5"),
    ]
    Refs(monkeypatch, refs, [])
    mirror = Mirror(
        monkeypatch,
        {
            "code-widgets": {1: _merged(), 2: _open(), 3: _merged(), 5: _merged()},
            "code-secret": {4: _merged()},
        },
    )
    _grants(monkeypatch, {"code-secret": False})
    rows = [
        _served(marked),
        _served(still_open),
        _served(rewritten),
        _served(secret),
        _served(kept, verified_by="human:ana", verified_sha256=kept["sha"], verified_at=_day(6)),
        {"status": "active"},  # a shared row's evidence: no memory to flag
    ]
    degradations.begin()

    flags = await reads.guidance_event_flags("o", rows)

    assert [f and (f.ref, f.state, f.at) for f in flags] == [
        ("#1", "merged", MERGED),
        None,
        None,
        None,
        None,
        None,
    ]
    assert ("code-secret", [4]) not in mirror.reads  # the restricted trunk is never read
    assert degradations.current() == []


@pytest.mark.asyncio
async def test_guidance_flags_fail_whole_and_say_so(monkeypatch: pytest.MonkeyPatch) -> None:
    head = _head(1)
    Refs(monkeypatch, [_ref(head, "1")], [])
    Mirror(monkeypatch, {"code-widgets": {1: _merged()}})

    async def slow(org: str, ns: str, numbers: list[int]) -> dict[int, list[dict]]:
        await asyncio.sleep(1)
        return {}

    async def broken(org: str, ns: str, numbers: list[int]) -> dict[int, list[dict]]:
        raise RuntimeError("mirror down")

    for read in (slow, broken):
        monkeypatch.setattr(memory_links, "item_states", read)
        degradations.begin()
        flags = await reads.guidance_event_flags("o", [_served(head)], timeout_s=0.05)
        assert flags == [None]
        assert any(
            n.startswith("use_guidance: event_state_unknown") for n in degradations.current()
        )


@pytest.mark.asyncio
async def test_registry_unread_returns_no_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before the self-service registry is read no repository is known: every row is
    served unflagged, and nothing is noted."""
    head = _head(1)
    Refs(monkeypatch, [_ref(head, "1")], [])
    Mirror(monkeypatch, {"code-widgets": {1: _merged()}})
    monkeypatch.setattr(repos, "_registry_loaded", False)
    degradations.begin()

    assert await reads.guidance_event_flags("o", [_served(head)]) == [None]
    assert degradations.current() == []


@pytest.mark.asyncio
async def test_flag_writer_names_others_with_sign_in_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With sign-in, a flag names the writer of a row the caller did not write ("unknown"
    for a row that records none) and nobody on the caller's own; without sign-in every row
    is the one user's, and no flag names a writer."""
    theirs, mine, nobodys = _head(1), _head(2, actor="human:bob"), _head(3, actor="")
    heads = [theirs, mine, nobodys]
    Refs(monkeypatch, [_ref(h, str(n)) for n, h in enumerate(heads, 1)], [])
    Mirror(monkeypatch, {"code-widgets": {1: _merged(), 2: _merged(), 3: _merged()}})
    _grants(monkeypatch, {})
    rows = [_served(h) for h in heads]

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "gateway")
    set_current_auth(
        AuthInfo(
            subject="bob",
            org="o",
            namespaces=("personal",),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        signed_in = await reads.guidance_event_flags("o", rows)
    finally:
        set_current_auth(None)
    assert [f.writer for f in signed_in if f] == ["human:ana", "", "unknown"]

    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    assert [f.writer for f in await reads.guidance_event_flags("o", rows) if f] == ["", "", ""]


# --- branch refs -------------------------------------------------------------------------


def _branch_head(n: int, branch: str = "feat/x") -> dict[str, Any]:
    """Memory `n`, tagged with the widgets repository, naming `branch` and no number."""
    return marked_head(
        f"Auth refactor in progress on branch {branch}.",
        mid=f"00000000-0000-0000-0000-00000000000{n}",
        memory_key=f"project/status/{n}",
        tags=[WIDGETS_TAG],
    )


@pytest.mark.asyncio
async def test_a_memory_naming_a_branch_is_marked_once_its_pr_merges(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ "in progress on branch feat/x", no number in the text: out of date once the PR
    from `feat/x` merges after the text was written, in every read."""
    head = _branch_head(1)
    Refs(monkeypatch, [_ref(head, "feat/x", cue="in_progress")], [head])
    mirror = Mirror(monkeypatch)

    assert await reads.guidance_event_flags("o", [_served(head)]) == [None]  # not merged yet

    mirror.branches = {"code-widgets": {"feat/x": {"pr": 41, "last_merged_at": MERGED}}}
    (flag,) = await reads.guidance_event_flags("o", [_served(head)])
    assert flag is not None
    assert (flag.ref, flag.kind, flag.state, flag.pr, flag.at) == (
        "feat/x",
        "branch",
        "merged",
        41,
        MERGED,
    )
    assert phrase(flag) == "branch feat/x merged in PR #41 2026-12-05"
    (marked,), _ = await _marked()
    assert (marked.head["mid"], marked.flag.ref, marked.flag.pr) == (head["mid"], "feat/x", 41)
    assert mirror.reads == [] and mirror.branch_reads[-1] == ("code-widgets", ["feat/x"])

    # a PR from the branch that merged before the text was written does not mark
    mirror.branches["code-widgets"]["feat/x"]["last_merged_at"] = datetime(2026, 11, 30, tzinfo=UTC)
    assert await reads.guidance_event_flags("o", [_served(head)]) == [None]


@pytest.mark.asyncio
async def test_branch_read_failure_keeps_number_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed branch read leaves only branch refs unknown: a served row whose number ref
    merged keeps its flag, a row whose only ref is a branch gets none, and the read says
    so."""
    by_number, by_branch = _head(1), _branch_head(2)
    refs = [_ref(by_number, "1"), _ref(by_branch, "feat/x", cue="in_progress")]
    Refs(monkeypatch, refs, [by_number, by_branch])
    Mirror(monkeypatch, {"code-widgets": {1: _merged()}})

    async def broken(org: str, ns: str, names: list[str]) -> dict[str, dict]:
        raise RuntimeError("branch read failed")

    monkeypatch.setattr(memory_links, "branch_states", broken)
    degradations.begin()

    flags = await reads.guidance_event_flags("o", [_served(by_number), _served(by_branch)])

    assert [f and (f.ref, f.state) for f in flags] == [("#1", "merged"), None]
    assert any(n.startswith("event_refs: branch_state_unknown") for n in degradations.current())
    assert not any(n.startswith("use_guidance:") for n in degradations.current())
    marked, _ = await _marked()
    assert [m.flag.ref for m in marked] == ["#1"]


# --- the head the marks are published with --------------------------------------------

local_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)


@local_clickhouse
@pytest.mark.asyncio
async def test_marked_head_keys() -> None:
    """The head `marked_memories` hands its callers is the real `heads_by_identity` row:
    its keys are the published ones (`marked_head()`'s), `mid` is the memory id as text,
    and there is no `memory_id` key."""
    mid = "00000000-0000-0000-0000-0000000000aa"
    ch = clickhouse_local.LocalCH(
        clickhouse_local.ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, status, version) VALUES "
        f"('o', 'personal', 'a', '-', '-', 'project/status/auth', '{mid}', '\"t\"', 'active', 1)",
    )
    (row,) = await link_store.heads_by_identity(
        "o",
        [link_store.StoredAt("personal", "a", "-", "-", "project/status/auth", mid)],
        scope=WHOLE_NAMESPACE,
        ch=ch,
    )
    assert tuple(row) == MARKED_HEAD_KEYS
    assert set(row) == set(marked_head())
    assert row["mid"] == mid and "memory_id" not in row


# --- refs of memories the caller's labels hide ---------------------------------------------

# A removal the caller does not hold: the head that carries it is hidden from the caller.
LAPSED = "team#0:everyone"
# By memory id, the hidden memory's refs sort before the others'.
HIDDEN = ("00000000-0000-0000-0000-0000000000a1", "project/status/hidden")
SHOWN = ("00000000-0000-0000-0000-0000000000a2", "project/status/shown")
SHOWN_TOO = ("00000000-0000-0000-0000-0000000000a3", "project/status/shown-too")


def _labelled_world(
    monkeypatch: pytest.MonkeyPatch,
    refs: list[tuple[tuple[str, str], str, str]],
    *,
    holds: bool,
    hidden: bool = True,
    edges: Sequence[tuple[str, str]] = (),
) -> None:
    """Namespace `personal` on clickhouse-local: the memory `HIDDEN`, whose head carries
    `LAPSED` (left out without `hidden`), the memories `SHOWN` and `SHOWN_TOO`, `refs`,
    each (memory, code namespace, ref) cued with wording a read honours, and `edges`, each
    a live `depends_on` edge (from key, to key); the caller holds `LAPSED` when `holds`,
    so reads every one."""
    setup = [
        clickhouse_local.ddl("memory"),
        clickhouse_local.ddl("memory_event_refs"),
        clickhouse_local.ddl("operator_edges"),
    ]
    memories = ((HIDDEN, [LAPSED]), (SHOWN, []), (SHOWN_TOO, []))
    for (mid, key), removed in memories if hidden else memories[1:]:
        setup.append(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            "memory_id, value, status, reach_removed, version) VALUES ('o', 'personal', 'a', "
            f"'-', '-', '{key}', '{mid}', '\"t\"', 'active', {removed!r}, 1)"
        )
    for (mid, key), cns, ref in refs:
        setup.append(
            "INSERT INTO loom.memory_event_refs (org, namespace, memory_id, code_namespace, "
            "ref, agent, user_id, session_id, memory_key, cue, cue_version, inputs_hash, "
            f"written_at, version) VALUES ('o', 'personal', '{mid}', '{cns}', '{ref}', 'a', "
            f"'-', '-', '{key}', 'in_progress', 1, 'h', '2026-12-01 09:00:00', 1)"
        )
    for from_key, to_key in edges:
        setup.append(
            "INSERT INTO loom.operator_edges (org, namespace, from_key, to_key, relation, "
            f"author, created_at) VALUES ('o', 'personal', '{from_key}', '{to_key}', "
            "'depends_on', 'human:a', '2026-12-01 09:00:00')"
        )
    ch = clickhouse_local.LocalCH(*setup)
    monkeypatch.setattr(store, "_default_client", lambda: ch)
    monkeypatch.setattr(link_store, "_default_client", lambda: ch)
    monkeypatch.setattr(operator_edges, "_default_client", lambda: ch)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={} if holds else {"personal": (LAPSED,)})

    label_scope.install(load)


@local_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("holds", [False, True], ids=["hidden", "held"])
async def test_the_gap_line_does_not_depend_on_a_memory_the_labels_hide(
    monkeypatch: pytest.MonkeyPatch, holds: bool
) -> None:
    """Fails when the startup slot's gap check counts a ref of a memory the caller's
    labels hide. The one memory that names a widgets PR carries a removal the caller does
    not hold: the gap line is left out, as where that memory names no PR. A caller who
    holds the removal reads the memory, and is shown the gap."""
    cov = coverage_for(None, "pr_history_off", tag=WIDGETS_TAG)

    async def gap(refs: list[tuple[tuple[str, str], str, str]]) -> OutOfDateGap | None:
        _labelled_world(monkeypatch, refs, holds=holds)
        return await reads._slot_gap("o", "personal", cov, ["code-widgets"])

    named, unnamed = await gap([(HIDDEN, "code-widgets", "1")]), await gap([])
    assert unnamed is None
    assert (named is not None) is holds
    if holds:
        assert named is not None and named.cause == "PR history is off"


@local_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("holds", [False, True], ids=["hidden", "held"])
async def test_the_ref_bound_counts_no_ref_of_a_memory_the_labels_hide(
    monkeypatch: pytest.MonkeyPatch, holds: bool
) -> None:
    """Fails when the namespace's ref read counts a ref of a memory the caller's labels
    hide toward its bound: `more` (memory.health's lower bound, the instruction check's
    refusal) would turn on, and the memories the caller reads would be crowded out, by a
    memory hidden from the caller. With a bound of two refs and one ref the caller
    reads, `more` is off whether the hidden memory names a PR or not; a caller who holds
    the removal reads both refs and fills the bound. Two refs the caller reads fill it
    whether or not the hidden memory, whose ref sorts first, names a PR: a read that left
    that ref out after its limit would hold one ref and turn `more` off."""
    monkeypatch.setattr(reads, "_NAMESPACE_REFS", 2)
    _grants(monkeypatch, {})
    Mirror(monkeypatch)  # no item is mirrored: nothing marks, so no head is read

    async def more(refs: list[tuple[tuple[str, str], str, str]]) -> bool:
        _labelled_world(monkeypatch, refs, holds=holds)
        marked, more = await _marked()
        assert marked == []
        return more

    shown = [(SHOWN, "code-widgets", "2")]
    assert await more(shown) is False
    assert await more([(HIDDEN, "code-widgets", "1"), *shown]) is holds
    both = [*shown, (SHOWN_TOO, "code-widgets", "3")]
    assert await more(both) is True
    assert await more([(HIDDEN, "code-widgets", "1"), *both]) is True


@local_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("holds", [False, True], ids=["hidden", "held"])
async def test_the_coverage_list_names_no_repository_only_a_hidden_memory_names(
    monkeypatch: pytest.MonkeyPatch, holds: bool
) -> None:
    """Fails when `memory.health`'s coverage list, and the skip cause `namespace.validate`
    reads from it, take a repository from a ref of a memory the caller's labels hide: the
    gears repository is named only by such a memory, and is listed only for a caller who
    holds its removal."""
    _grants(monkeypatch, {})
    _labelled_world(
        monkeypatch,
        [(HIDDEN, "code-gears", "1"), (SHOWN, "code-widgets", "2")],
        holds=holds,
    )
    tags = {tag for tag, _ in await _coverage()}
    assert tags == ({WIDGETS_TAG, GEARS_TAG} if holds else {WIDGETS_TAG})


@local_clickhouse
@pytest.mark.asyncio
@pytest.mark.upstream_edges
@pytest.mark.parametrize("holds", [False, True], ids=["hidden", "held"])
async def test_memory_health_answers_alike_with_and_without_a_memory_the_labels_hide(
    monkeypatch: pytest.MonkeyPatch, holds: bool
) -> None:
    """Fails when a `staleness` field of `memory.health` depends on a memory the caller's
    labels hide. That memory names a PR of the gears repository and an issue of a
    repository not indexed here, its ref would fill the ref bound of two beside the one
    ref the caller reads, and it rests on a memory the caller reads through a
    `depends_on` edge. A caller who does not hold its removal gets the answer it gets
    where that memory was never written; one who holds it is told of both repositories,
    of the bound and of the edge."""
    from server.memory.app import upstream_worklist

    monkeypatch.setattr(reads, "_NAMESPACE_REFS", 2)
    # no time is left for the upstream count: only whether an edge may raise a note decides
    monkeypatch.setattr(upstream_worklist, "HEALTH_SLICE_S", 0.0)
    _grants(monkeypatch, {})
    Mirror(monkeypatch)

    async def staleness(hidden: bool) -> dict[str, Any]:
        refs = [(SHOWN, "code-widgets", "2")]
        if hidden:
            refs += [(HIDDEN, "code-gears", "1"), (HIDDEN, UNINDEXED_TAG, "3")]
        edges = [(HIDDEN[1], SHOWN[1])] if hidden else []
        _labelled_world(monkeypatch, refs, holds=holds, hidden=hidden, edges=edges)
        out = await handle_memory_health(
            MemoryHealthInput(org="o", namespace="personal", events_only=True)
        )
        return out.staleness.model_dump()

    without, with_hidden = await staleness(False), await staleness(True)
    assert [c["repo_tag"] for c in without["event_coverage"]] == [WIDGETS_TAG]
    assert (without["event_flagged_lower_bound"], without["upstream_edges"]) == (False, False)
    if not holds:
        assert with_hidden == without
        return
    assert {c["repo_tag"] for c in with_hidden["event_coverage"]} == {
        WIDGETS_TAG,
        GEARS_TAG,
        UNINDEXED_TAG,
    }
    assert with_hidden["event_flagged_lower_bound"] is True
    assert (with_hidden["upstream_edges"], with_hidden["upstream_flagged_lower_bound"]) == (
        True,
        True,
    )


# --- refs into repositories the caller may not read ----------------------------------------


@local_clickhouse
@pytest.mark.asyncio
@pytest.mark.parametrize("reads_secret", [False, True], ids=["unread", "read"])
async def test_the_ref_bound_counts_no_ref_into_a_repository_the_caller_cannot_read(
    monkeypatch: pytest.MonkeyPatch, reads_secret: bool
) -> None:
    """Fails when the namespace's ref read counts a ref into a repository the caller may
    not read toward its bound: `more` (memory.health's lower bound, the instruction
    plan's refusal of its whole check) would turn on, and the widgets ref the caller reads
    would be crowded out, by refs it may not read. Two refs into the restricted
    repository sort first and the bound is two refs: a caller who may not read it reads
    the widgets ref, asks the mirror of its item and gets `more` off; one who may read it
    fills the bound with the restricted refs."""
    monkeypatch.setattr(reads, "_NAMESPACE_REFS", 2)
    _grants(monkeypatch, {"code-secret": reads_secret})
    mirror = Mirror(monkeypatch)  # no item is mirrored: nothing marks, so no head is read
    refs = [(SHOWN, "code-secret", "1"), (SHOWN, "code-secret", "3")]
    _labelled_world(monkeypatch, [*refs, (SHOWN_TOO, "code-widgets", "2")], holds=True)

    marked, more = await _marked()

    assert marked == []
    if reads_secret:
        assert (more, mirror.reads) == (True, [("code-secret", [1, 3])])
    else:
        assert (more, mirror.reads) == (False, [("code-widgets", [2])])


@local_clickhouse
@pytest.mark.asyncio
async def test_the_coverage_list_takes_its_places_from_repositories_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a repository the caller may not read takes a place of the coverage list
    (`memory.health`'s `event_coverage`, validate's skip cause) and pushes a repository it
    reads out, or when the places go by the order the refs happen to be read in. With one
    place, the restricted repository, named by its trunk and by its tag, leaves the place
    to the widgets repository; with no widgets ref, to the repository not indexed here,
    whose tag sorts after the restricted one's; a caller who may read the restricted
    repository is given it. Of two repositories the caller reads, the place goes to the
    one first by name (gears). The refs are written in the order that a read with no
    order of its own meets last (clickhouse-local reads the newest part first)."""
    monkeypatch.setattr(reads, "_COVERAGE_REPOS", 1)
    secret = [(SHOWN, UNINDEXED_TAG, "4"), (SHOWN, SECRET_TAG, "2"), (SHOWN, "code-secret", "1")]

    async def listed(refs: list[tuple[tuple[str, str], str, str]]) -> list[str]:
        _labelled_world(monkeypatch, refs, holds=True)
        return [tag for tag, _ in await _coverage()]

    _grants(monkeypatch, {"code-secret": False})
    assert await listed([(SHOWN_TOO, "code-widgets", "3"), *secret]) == [WIDGETS_TAG]
    assert await listed(secret) == [UNINDEXED_TAG]
    _grants(monkeypatch, {})
    assert await listed(secret) == [SECRET_TAG]
    by_name = [(SHOWN_TOO, "code-gears", "2"), (SHOWN, "code-widgets", "1")]
    assert await listed(by_name) == [GEARS_TAG]


@local_clickhouse
@pytest.mark.asyncio
async def test_a_repository_named_by_its_trunk_and_its_tag_takes_one_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the widgets repository, named by the refs of its trunk and by its tag,
    takes two of the coverage list's places: with two, the repository not indexed here
    whose tag sorts after the widgets tag would be left out."""
    monkeypatch.setattr(reads, "_COVERAGE_REPOS", 2)
    _grants(monkeypatch, {})
    last = "repo:ffffffffff"
    refs = [(SHOWN, "code-widgets", "1"), (SHOWN, WIDGETS_TAG, "1"), (SHOWN, last, "2")]
    _labelled_world(monkeypatch, refs, holds=True)
    assert [tag for tag, _ in await _coverage()] == [WIDGETS_TAG, last]
    # the header's repository keeps its one place, first
    assert [tag for tag, _ in await _coverage(repo_tag=WIDGETS_TAG)] == [WIDGETS_TAG, last]


# --- repositories with no id -------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_repository_with_no_id_has_its_refs_read_and_its_coverage_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when two repositories whose remotes give no id, which share the tag '',
    count as one, so the refs into the second one's trunk go unread (memory.health's
    count, validate's check and the instruction plan's check miss its memories), or when
    the coverage list leaves either out for having no tag. Each has its refs read, and
    is listed under its name with the tag ''."""
    set_registry_repos(
        [
            repo_entry("git@host:widgets.git", "code-a", "widgets"),
            repo_entry("git@host:gears.git", "code-b", "gears"),
        ],
        frozenset(),
    )
    first, second = _head(1), _head(2)
    Refs(
        monkeypatch,
        [_ref(first, "1", cns="code-a"), _ref(second, "2", cns="code-b")],
        [first, second],
        named=["code-a", "code-b"],
    )
    mirror = Mirror(monkeypatch)  # no item is mirrored: nothing marks
    _grants(monkeypatch, {})

    assert await _marked() == ([], False)
    assert sorted(mirror.reads) == [("code-a", [1]), ("code-b", [2])]
    coverage, _ = await _health_coverage()
    assert [(c["repo"], c["repo_tag"]) for c in coverage] == [("widgets", ""), ("gears", "")]


# --- where reach is checked ----------------------------------------------------------------


def _counted(
    monkeypatch: pytest.MonkeyPatch, reach: dict[str, bool | None] | None = None
) -> tuple[list[str], list[list[str]]]:
    """The code namespaces each reach check asks about, in order, answered from `reach`
    (True for any other), and the namespaces of each `trunk_reach`."""
    asked: list[str] = []
    reaches: list[list[str]] = []
    real = reads.trunk_reach

    async def row_reach(org: str, namespace: str, role: Any = None) -> bool | None:
        if namespace.startswith("code-"):
            asked.append(namespace)
        return (reach or {}).get(namespace, True)

    async def trunk_reach(org: str, namespaces: Sequence[str], **kw: Any) -> reads.TrunkReach:
        reaches.append(list(namespaces))
        return await real(org, namespaces, **kw)

    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(reads, "trunk_reach", trunk_reach)
    return asked, reaches


@pytest.mark.asyncio
async def test_memory_health_checks_each_repository_its_refs_name_once_and_no_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.health checks reach on a repository no ref of the namespace names
    (a check can read the caller's grants, a platform grant's admission leaves an audit
    row, and a grant that could not be read is noted, so each would grow with the org's
    repositories), or checks one twice for its two reads, the refs and the coverage list.
    The refs name widgets by its trunk and gears by its tag. The restricted repository,
    whose grant cannot be read, is asked and noted only once a ref names it."""
    head = _head(1)
    refs = Refs(monkeypatch, [_ref(head, "1")], [head], named=[GEARS_TAG])
    mirror = Mirror(monkeypatch)
    asked, reaches = _counted(monkeypatch, {"code-secret": None})
    degradations.begin()

    coverage, _ = await _health_coverage()

    assert (reaches, refs.named_reads) == ([["personal"]], ["personal"])
    assert asked == ["code-gears", "code-widgets"]
    assert mirror.reads == [("code-widgets", [1])]
    assert [c["repo_tag"] for c in coverage] == [GEARS_TAG, WIDGETS_TAG]
    assert "identity: code_links_unverified" not in degradations.current()

    refs.named.append("code-secret")
    asked.clear()
    coverage, body = await _health_coverage()
    assert asked == ["code-gears", "code-secret", "code-widgets"]
    assert [c["repo_tag"] for c in coverage] == [GEARS_TAG, WIDGETS_TAG]
    assert "git.example.internal" not in body
    assert "identity: code_links_unverified" in degradations.current()


@pytest.mark.asyncio
async def test_an_instruction_plan_checks_each_repository_once_over_its_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the plan's out-of-date check reads reach once for each namespace it
    checks, checks a repository twice because the refs of two namespaces name it, or
    checks one no ref names. Both namespaces name widgets, one gears too."""
    from server.memory.app import instructions_plan as plan

    one, two = _head(1), _head(2, namespace="team")
    refs = [_ref(one, "1"), _ref(two, "2"), _ref(two, "3", cns="code-gears")]
    named = Refs(monkeypatch, refs, [one, two])
    mirror = Mirror(monkeypatch)
    asked, reaches = _counted(monkeypatch)
    monkeypatch.setattr(plan, "trunk_reach", reads.trunk_reach)
    groups = {
        h["namespace"]: [
            plan._Memory(
                namespace=h["namespace"],
                memory_id=h["mid"],
                identity=("o", h["namespace"], h["agent"], "-", "-", h["memory_key"]),
            )
        ]
        for h in (one, two)
    }

    results = await plan._out_of_date_all("o", groups)

    assert [(ns, flags) for ns, flags, _ in results] == [("personal", {}), ("team", {})]
    assert (reaches, sorted(named.named_reads)) == ([["personal", "team"]], ["personal", "team"])
    assert asked == ["code-gears", "code-widgets"]
    assert sorted(mirror.reads) == [
        ("code-gears", [3]),
        ("code-widgets", [1]),
        ("code-widgets", [2]),
    ]


@pytest.mark.asyncio
async def test_a_signed_in_callers_reach_is_asked_of_one_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With a caller signed in, the checks go through one gate (`authz.CachedGate`), which
    reads the caller's grants once for them all. Fails when a repository no ref names is
    asked, a named one is asked twice, or the checks go through more than one gate. A
    grant that could not be read on a named repository leaves it out and is noted."""
    head = _head(1)
    Refs(monkeypatch, [_ref(head, "1")], [head], named=[GEARS_TAG, "code-secret"])
    asked: list[tuple[int, str]] = []

    async def verdict(gate: Any, namespace: str, role: Any, **kw: Any) -> bool | None:
        asked.append((id(gate), namespace))
        return None if namespace == "code-secret" else True

    monkeypatch.setattr(authz.CachedGate, "verdict", verdict)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "gateway")
    set_current_auth(
        AuthInfo(
            subject="bob",
            org="o",
            namespaces=("personal",),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    degradations.begin()
    try:
        reach = await reads.trunk_reach("o", ["personal"])
    finally:
        set_current_auth(None)

    assert [ns for _, ns in asked] == ["code-gears", "code-secret", "code-widgets"]
    assert len({gate for gate, _ in asked}) == 1
    assert reach.readable == {"code-gears", "code-widgets"}
    assert "identity: code_links_unverified" in degradations.current()


# --- memory.get --------------------------------------------------------------------------


def _get_row(
    text: str = "Auth refactor in progress, waiting on PR #1. See #2.", **over: Any
) -> MemoryRow:
    """A memory.get row tagged with the widgets repository."""
    base: dict[str, Any] = {
        "memory_id": "00000000-0000-0000-0000-000000000001",
        "org": "o",
        "namespace": "personal",
        "agent": "claude-code",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "project/status/auth",
        "memory_type": "semantic",
        "value": text,
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": WRITTEN,
        "expires_at": None,
        "tags": [WIDGETS_TAG],
        "content_sha256": hashlib.sha256(json.dumps(text).encode()).hexdigest(),
    }
    return MemoryRow(**(base | over))


@pytest.mark.asyncio
async def test_memory_get_serves_each_ref_of_the_current_text_with_its_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = head_of(_get_row())
    refs = [
        _ref(head, "2", cue=""),
        _ref(head, "1"),
        _ref(head, "3", inputs_hash="made-from-older-text"),
        _ref(head, "4", cns=UNINDEXED_TAG),  # coverage only
        _ref(head, "5", cns="code-secret"),
    ]
    Refs(monkeypatch, refs, [])
    mirror = Mirror(
        monkeypatch, {"code-widgets": {1: _merged(), 2: _open()}, "code-secret": {5: _merged()}}
    )
    _grants(monkeypatch, {"code-secret": False})

    events = await reads.events_of("o", head)

    assert [e.model_dump() for e in events] == [
        {
            "ref": "#1",
            "kind": "pr",
            "state": "merged",
            "state_reason": "",
            "at": MERGED,
            "cue": "in_progress",
            "marks": True,
            "pr": 0,
        },
        {
            "ref": "#2",
            "kind": "issue",
            "state": "open",
            "state_reason": "",
            "at": None,
            "cue": "",
            "marks": False,
            "pr": 0,
        },
    ]
    assert mirror.reads == [("code-widgets", [1, 2])]

    # an attestation of the current text after the event keeps the memory
    kept = head_of(
        _get_row(
            verified_by="human:ana",
            verified_sha256=head["sha"],
            verified_at=_day(6),
        )
    )
    assert [e.marks for e in await reads.events_of("o", kept)] == [False, False]


@pytest.mark.asyncio
async def test_memory_get_serves_numbers_in_numeric_order_then_branches_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refs of one repository: numbers by value, then branches by name; a merged
    branch names the PR that merged it."""
    head = head_of(_get_row())
    Refs(monkeypatch, [_ref(head, r) for r in ("12", "feat/x", "3", "fix/a")], [])
    Mirror(
        monkeypatch,
        {"code-widgets": {3: _open(), 12: _open()}},
        {"code-widgets": {"fix/a": {"pr": 41, "last_merged_at": MERGED}}},
    )

    events = await reads.events_of("o", head)

    assert [(e.ref, e.pr) for e in events] == [("#3", 0), ("#12", 0), ("feat/x", 0), ("fix/a", 41)]


@pytest.mark.asyncio
async def test_memory_get_serves_no_events_while_the_registry_is_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    head = head_of(_get_row())
    Refs(monkeypatch, [_ref(head, "1")], [])
    Mirror(monkeypatch, {"code-widgets": {1: _merged()}})
    monkeypatch.setattr(repos, "_registry_loaded", False)
    degradations.begin()

    assert await reads.events_of("o", head) == []
    assert any(n.startswith("memory.get: events_dropped") for n in degradations.current())


@pytest.mark.asyncio
@pytest.mark.parametrize("tags", [[], [UNINDEXED_TAG]])
async def test_memory_get_reads_no_refs_of_a_memory_in_no_trunk(
    monkeypatch: pytest.MonkeyPatch, tags: list[str]
) -> None:
    """A memory of no repository, or of one not indexed here, can hold only `repo:` tag
    rows, which memory.get does not serve: it reads none."""
    asked: list[list[tuple[str, str]]] = []

    async def refs_for_memories(org: str, keys: list[tuple[str, str]]) -> list[dict[str, Any]]:
        asked.append(keys)
        return []

    monkeypatch.setattr(store, "refs_for_memories", refs_for_memories)
    assert await reads.events_of("o", head_of(_get_row(tags=tags))) == []
    assert asked == []
    # the same memory tagged with an indexed repository reads its refs
    assert await reads.events_of("o", head_of(_get_row())) == []
    assert len(asked) == 1


# --- coverage on memory.health and validate's skip cause --------------------------------


def _with_repo(tag: str) -> Any:
    return request_repo.set_request_repo(tag)


async def _health_coverage() -> tuple[list[dict[str, Any]], str]:
    out = await handle_memory_health(
        MemoryHealthInput(org="o", namespace="personal", events_only=True)
    )
    return [c.model_dump() for c in out.staleness.event_coverage], out.model_dump_json()


@pytest.mark.asyncio
async def test_health_coverage_skips_unreadable_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """A viewer of the namespace without a grant on the restricted repository its
    memories name sees neither that repository nor its internal forge host, nor whether
    it is configured when its tag comes in the X-Loom-Repo header."""
    Refs(monkeypatch, [], [], named=["code-secret", "code-widgets"])
    Mirror(monkeypatch)
    _grants(monkeypatch, {"code-secret": False})

    token = _with_repo(GEARS_TAG)
    try:
        coverage, body = await _health_coverage()
    finally:
        request_repo._REQUEST_REPO.reset(token)
    assert [(c["repo"], c["repo_tag"], c["state"]) for c in coverage] == [
        ("github.com/acme/gears", GEARS_TAG, "on"),
        ("github.com/acme/widgets", WIDGETS_TAG, "on"),
    ]
    assert "git.example.internal" not in body and "secret" not in body

    unindexed = (await event_coverage("o", UNINDEXED_TAG, cfg=None)).model_dump()
    token = _with_repo(SECRET_TAG)
    try:
        coverage, body = await _health_coverage()
    finally:
        request_repo._REQUEST_REPO.reset(token)
    first = coverage[0]
    assert first["repo_tag"] == SECRET_TAG and first["cause"] == "repo_not_indexed"
    # field for field the answer a repository no entry names gets, its tag apart
    assert first | {"repo_tag": "T", "line": first["line"].replace(SECRET_TAG, "T")} == (
        unindexed | {"repo_tag": "T", "line": unindexed["line"].replace(UNINDEXED_TAG, "T")}
    )
    assert [c["repo_tag"] for c in coverage] == [SECRET_TAG, WIDGETS_TAG]
    assert "git.example.internal" not in body and "acme/secret" not in body

    # a grant that could not be read hides the entry too, and says so
    _grants(monkeypatch, {"code-secret": None})
    degradations.begin()
    token = _with_repo(SECRET_TAG)
    try:
        coverage, body = await _health_coverage()
    finally:
        request_repo._REQUEST_REPO.reset(token)
    assert [(c["repo_tag"], c["cause"]) for c in coverage] == [
        (SECRET_TAG, "repo_not_indexed"),
        (WIDGETS_TAG, ""),
    ]
    assert "git.example.internal" not in body
    assert "identity: code_links_unverified" in degradations.current()


@pytest.mark.asyncio
async def test_skip_cause_ignores_unreadable_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    """The restricted repository's forge has no PR history, which would skip the check:
    a caller who may not read it gets no answer that names its state."""
    Refs(monkeypatch, [], [], named=["code-secret"])
    _grants(monkeypatch, {"code-secret": False})
    assert await _skip_cause() == ""

    _grants(monkeypatch, {})
    assert await _skip_cause() == "forge_unsupported"


@pytest.mark.asyncio
async def test_coverage_of_a_repository_not_indexed_here_shows_only_its_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Refs(monkeypatch, [], [], named=[UNINDEXED_TAG, "code-widgets"])
    tags = await _coverage()
    assert [(tag, cfg.namespace if cfg else None) for tag, cfg in tags] == [
        (WIDGETS_TAG, "code-widgets"),
        (UNINDEXED_TAG, None),
    ]
    # the widgets coverage is on: nothing to skip
    assert await _skip_cause() == ""
