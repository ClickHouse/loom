"""A memory an instruction file of the request's repository already carries is left out of
what is served (`server.memory.app.instruction_hide`): on the search pool, the tier rows,
`context.pack`'s startup recall and `memory.for_file`, and not from the searches whose hits
are not served (`memory.apply`'s search target, `memory.ask`'s pool). The refs store is
faked; the request's repository and client are set as the transport sets them."""

from __future__ import annotations

import time
import uuid
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import instruction_hide as hide
from server.memory.domain.request_repo import set_request_client, set_request_repo
from server.memory.store import instructions as refs_store
from server.memory.store.instructions import RefRow, RepoRefs
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.clock_fake import ManualClock
from tests.unit.instruction_refs_fakes import refs_on_local

ORG, REPO, NS = "acme", "0123456789", "app"
KEY = "conventions/format"
SHA = "aaaaaaaa" + "1" * 56  # the memory's current content hash
OLD = "bbbbbbbb" + "2" * 56  # the hash of an older version of it
BOTH = ("claude-code", "codex")


def _ref(
    key: str = KEY,
    *,
    sha8: str = SHA[:8],
    state: str = "present",
    loaded_by: tuple[str, ...] = BOTH,
    namespace: str = NS,
) -> RefRow:
    return RefRow(
        namespace=namespace,
        memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}/{key}")),
        agent="a",
        user_id="-",
        session_id="-",
        memory_key=key,
        path="AGENTS.md",
        content_sha8=sha8,
        state=state,
        loaded_by=loaded_by,
    )


class _Store:
    """The refs store as the hide reads it, counting each read and keeping the names each
    read binds. A name in `over` holds more refs than a read keeps."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.refs: list[RefRow] = []
        self.org_reads = 0
        self.repo_reads = 0
        self.names: list[list[str]] = []
        self.over: frozenset[str] = frozenset()
        self.fail: Exception | None = None
        monkeypatch.setattr(hide.store, "org_has_refs", self._org_has_refs)
        monkeypatch.setattr(hide.store, "refs_for_repo", self._refs_for_repo)

    async def _org_has_refs(self, org: str, **_: Any) -> bool:
        self.org_reads += 1
        return bool(self.refs)

    async def _refs_for_repo(self, org: str, repo_id: str, names: list[str], **_: Any) -> RepoRefs:
        self.repo_reads += 1
        self.names.append(list(names))
        if self.fail is not None:
            raise self.fail
        assert (org, repo_id) == (ORG, REPO)
        return RepoRefs(
            {ref.key: ref for ref in self.refs if ref.namespace in names},
            self.over & frozenset(names),
        )


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    return _Store(monkeypatch)


@pytest.fixture
def drops(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, int]]:
    """The drops metric, as (stage, reason, n)."""
    seen: list[tuple[str, str, int]] = []

    def record(*, stage: str, reason: str, n: int = 1) -> None:
        seen.append((stage, reason, n))

    monkeypatch.setattr(hide, "record_memory_drop", record)
    return seen


def _from(client: str = "claude-code", repo: str = f"repo:{REPO}") -> None:
    """The request's headers, as the transport publishes them (this test's context only)."""
    set_request_repo(repo)
    set_request_client(client)


def _hit(key: str = KEY, sha: str = SHA, *, namespace: str = "") -> SimpleNamespace:
    """A search hit as a leg stamps it: its row's identity and content hash."""
    return SimpleNamespace(
        memory_key=key, namespace=namespace, _row_identity=("a", "-", "-"), _row_content_sha256=sha
    )


async def _served(hits: list[Any]) -> list[str]:
    await hide.drop_stated(ORG, NS, hits, op="memory.search", surface="search")
    return [h.memory_key for h in hits]


# --- which refs hide which hits ---------------------------------------------------------


async def test_no_header_hides_nothing(store: _Store) -> None:
    store.refs = [_ref()]
    set_request_client("claude-code")  # a client alone names no repository
    assert await _served([_hit(), _hit("other")]) == [KEY, "other"]
    assert (store.org_reads, store.repo_reads) == (0, 0)


async def test_present_same_hash_hidden(store: _Store, drops: list[Any]) -> None:
    store.refs = [_ref()]
    _from()
    hits = [_hit(), _hit("other")]
    assert await hide.drop_stated(ORG, NS, hits, op="memory.search", surface="search") == 1
    assert [h.memory_key for h in hits] == ["other"]
    assert drops == [("instruction_file", "search", 1)]


async def test_kept_same_hash_hidden(store: _Store) -> None:
    store.refs = [_ref(state="kept")]
    _from()
    assert await _served([_hit(), _hit("other")]) == ["other"]


async def test_changed_hash_is_served(store: _Store, drops: list[Any]) -> None:
    """The memory was revised after its line merged: the line no longer states it."""
    store.refs = [_ref(sha8=OLD[:8])]
    _from()
    assert await _served([_hit()]) == [KEY]
    assert drops == []


async def test_declined_is_served(store: _Store) -> None:
    store.refs = [_ref(state="declined")]
    _from()
    assert await _served([_hit()]) == [KEY]


async def test_unset_hash_is_served(store: _Store) -> None:
    """A hit whose leg read no hash, or an old row's unset one, is always served."""
    store.refs = [_ref(sha8=""), _ref("zero", sha8="0")]
    _from()
    no_identity = _hit("other")
    no_identity._row_identity = None
    assert await _served([_hit(sha=""), _hit("zero", sha="0"), no_identity]) == [
        KEY,
        "zero",
        "other",
    ]


async def test_another_namespace_is_served(store: _Store) -> None:
    """The same key in another namespace is another memory."""
    store.refs = [_ref(namespace="team")]
    _from()
    assert await _served([_hit()]) == [KEY]
    assert await _served([_hit(namespace="team")]) == []


async def test_a_ref_hides_its_key_under_either_name_of_the_namespace(
    store: _Store, drops: list[Any]
) -> None:
    """A ref stays under the name its key was synced in, and a labelled write moves the key
    between a namespace and its derived shadow with its id: a ref under either name hides
    the key's row under the other, at the hash it holds, on the search pool and in
    memory.for_file. Fails when the hide matches a row by the name it is stored under."""
    shadow = f"{NS}~derived"
    store.refs = [_ref(), _ref("labelled", namespace=shadow)]
    _from()
    assert await _served([_hit(namespace=shadow), _hit("labelled"), _hit("other")]) == ["other"]
    row = {"agent": "a", "user_id": "-", "session_id": "-", "content_sha256": SHA}
    rows = [
        row | {"namespace": shadow, "memory_key": KEY},
        row | {"namespace": NS, "memory_key": "labelled"},
    ]
    refs = await hide.present_refs(ORG, hide.row_targets(rows), op="memory.for_file")
    kept, dropped = hide.drop_stated_rows(rows, refs)
    assert (kept, dropped) == ([], 2)


async def test_claude_md_line_not_hidden_for_codex(store: _Store) -> None:
    """A standalone CLAUDE.md is loaded by Claude Code alone."""
    store.refs = [_ref(loaded_by=("claude-code",))]
    _from("claude-code")
    assert await _served([_hit()]) == []
    _from("codex")
    assert await _served([_hit()]) == [KEY]


async def test_agents_md_line_hidden_for_claude_only_when_imported(store: _Store) -> None:
    """AGENTS.md beside a CLAUDE.md with text: Codex loads it, and Claude Code only where
    that CLAUDE.md imports it (`loaded_by` as the plugin works it out from the tree)."""
    store.refs = [_ref("standalone", loaded_by=("codex",)), _ref("imported", loaded_by=BOTH)]
    hits = ["standalone", "imported"]
    _from("codex")
    assert await _served([_hit(k) for k in hits]) == []
    _from("claude-code")
    assert await _served([_hit(k) for k in hits]) == ["standalone"]


async def test_no_client_header_hides_only_rows_both_load(store: _Store) -> None:
    store.refs = [_ref("both", loaded_by=BOTH), _ref("codex-only", loaded_by=("codex",))]
    _from(client="")
    assert await _served([_hit("both"), _hit("codex-only")]) == ["codex-only"]


async def test_two_refs_of_one_key_and_hash_add_their_clients(store: _Store) -> None:
    """Two refs naming one key at one hash (two memory ids of the key) hide it from the
    clients of either."""
    store.refs = [
        _ref(loaded_by=("claude-code",)),
        replace(_ref(loaded_by=("codex",)), memory_id=str(uuid.uuid4())),
    ]
    _from(client="")
    assert await _served([_hit()]) == []


async def test_empty_loaded_by_hides_nothing(store: _Store) -> None:
    store.refs = [_ref(loaded_by=())]
    for client in ("claude-code", "codex", ""):
        _from(client)
        assert await _served([_hit()]) == [KEY]


async def test_watermark_row_hides_nothing(store: _Store) -> None:
    store.refs = [_ref(state="synced"), _ref("other")]
    _from()
    masks = (await hide.present_refs(ORG, [NS], op="memory.search")).masks
    assert list(masks) == [(NS, "a", "-", "-", "other", SHA[:8])]


# --- reads and caching ------------------------------------------------------------------


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_refs_of_a_namespace_that_sorts_first_push_none_of_the_callers_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace the caller does not read sorts before the caller's and holds 5,000 refs
    of the repository, as many as one read keeps: the real statement still reads the
    caller's ref, and its memory is hidden. Fails when the read keeps the first refs of
    the org in sort-key order, which are all the other namespace's."""
    ch = await refs_on_local(
        tmp_path, ORG, REPO, [_ref()], crowd="a-ops", n=refs_store.REFS_PER_NAMESPACE
    )
    monkeypatch.setattr(refs_store, "_default_client", lambda: ch)
    _from()
    assert await _served([_hit(), _hit("other")]) == ["other"]


async def test_the_read_binds_the_served_rows_namespaces_and_their_shadows(store: _Store) -> None:
    """The refs are read for the namespaces the hits sit in, each with its derived shadow,
    the uncached ones in one statement: a ref of another namespace is never read. Fails
    when the read binds no names or another namespace's."""
    store.refs = [_ref(), _ref(namespace="team"), _ref(namespace="platform")]
    _from()
    assert await _served([_hit(), _hit(namespace="team~derived")]) == []
    assert await _served([_hit(namespace="team")]) == []
    assert store.names == [["app", "app~derived", "team", "team~derived"]]


async def test_a_namespace_past_the_cap_hides_nothing_and_says_so(store: _Store) -> None:
    """A namespace whose refs, or its shadow's, pass the read's cap hides nothing, as a
    failed read does, and notes a partial answer, from the cache too; another namespace
    of the same request is read whole and hides as before. Fails when a namespace past
    the cap hides the refs the read kept, or silently."""
    store.refs = [_ref(), _ref(namespace="team")]
    store.over = frozenset({"team~derived"})
    _from()
    for _ in range(2):
        degradations.begin()
        hits = [_hit(), _hit(namespace="team"), _hit("other")]
        assert await _served(hits) == [KEY, "other"]
        assert degradations.current() == [
            "memory.search: instruction_refs_over_cap (more than 5,000 in team)"
        ]
    assert store.repo_reads == 1
    degradations.begin()
    assert await _served([_hit()]) == []
    assert degradations.current() == [], "a namespace within the cap notes nothing"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_another_users_refs_before_the_callers_past_the_cap_change_nothing_hidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The served row's namespace holds its ref and two refs of another user's memories,
    past the read's cap (2 here), which the real statement reads too. Whether the other
    user's refs sort before the row's ref, so the cut drops it, or after it, the row is
    served and the answer notes the cap. Fails when the hide acts on the refs the read
    kept: the row is hidden only when its ref sorts first."""
    monkeypatch.setattr(refs_store, "REFS_PER_NAMESPACE", 2)
    _from()
    answers = []
    for mine, theirs in (
        ("ffffffff", ("00000001", "00000002")),
        ("00000001", ("fffffffe", "ffffffff")),
    ):
        shown = replace(_ref(), memory_id=f"{mine}-0000-4000-8000-000000000000")
        others = [
            replace(
                _ref(f"theirs/{i}"), user_id="bob", memory_id=f"{i}-0000-4000-8000-000000000000"
            )
            for i in theirs
        ]
        path = tmp_path / mine
        path.mkdir()
        ch = await refs_on_local(path, ORG, REPO, [shown, *others], crowd="a-ops", n=0)
        monkeypatch.setattr(refs_store, "_default_client", lambda ch=ch: ch)
        hide._PRESENT.clear()
        degradations.begin()
        answers.append((await _served([_hit(), _hit("other")]), degradations.current()))
    assert (
        answers[0]
        == answers[1]
        == (
            [KEY, "other"],
            ["memory.search: instruction_refs_over_cap (more than 2 in app)"],
        )
    )


@pytest.mark.parametrize("refs", ["none", "another-namespace"])
async def test_failed_read_serves_and_is_noted_whatever_the_org_holds(
    store: _Store, refs: str
) -> None:
    """No probe of whether the org holds a ref gates the read, so a failed read is noted
    whether the org holds no ref or only refs of a namespace the caller does not read.
    Fails when the note depends on refs of another namespace."""
    store.refs = [_ref(namespace="team")] if refs == "another-namespace" else []
    store.fail = RuntimeError("ClickHouse unreachable")
    _from()
    degradations.begin()
    assert await _served([_hit()]) == [KEY]
    assert degradations.current() == ["memory.search: instruction_refs_unread (RuntimeError)"]


async def test_one_read_serves_both_clients(store: _Store) -> None:
    store.refs = [_ref(loaded_by=("claude-code",))]
    _from("claude-code")
    assert await _served([_hit()]) == []
    _from("codex")
    assert await _served([_hit()]) == [KEY]
    assert (store.org_reads, store.repo_reads) == (0, 1)


async def test_a_repository_without_refs_is_read_once_per_ttl(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An org with no ref reads the repository's refs once a minute per replica, as one
    that holds some does: no probe of the org spares it the read."""
    from server.core import ttl_cache

    clock = ManualClock(t=time.monotonic())
    monkeypatch.setattr(ttl_cache, "time", clock)
    _from()
    for _ in range(3):
        assert await _served([_hit()]) == [KEY]
    assert (store.org_reads, store.repo_reads) == (0, 1)
    clock.advance(61)
    assert await _served([_hit()]) == [KEY]
    assert (store.org_reads, store.repo_reads) == (0, 2)


async def test_no_hits_read_nothing(store: _Store) -> None:
    store.refs = [_ref()]
    _from()
    assert await hide.drop_stated(ORG, NS, [], op="memory.search", surface="search") == 0
    assert (store.org_reads, store.repo_reads) == (0, 0)


async def test_forget_drops_org_entries(store: _Store) -> None:
    """A sync on this replica is served at once: `forget` drops the org's cached refs."""
    _from()
    assert await _served([_hit()]) == [KEY]  # the repository has no ref yet, and that is cached
    store.refs = [_ref()]
    assert await _served([_hit()]) == [KEY]
    hide.forget(ORG)
    assert await _served([_hit()]) == []
    assert store.repo_reads == 2


async def test_a_read_a_sync_forgets_while_it_runs_is_not_kept(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sync on this replica can write a ref and `forget` the org while a cold read of the
    repository's refs runs: what the read saw predates the write. The read serves its
    request and keeps nothing, so the next request reads again and hides the memory.
    Fails when the read is kept for the TTL."""
    _from()
    read = store._refs_for_repo

    async def written_during(org: str, repo_id: str, names: list[str], **kw: Any) -> RepoRefs:
        found = await read(org, repo_id, names, **kw)
        store.refs = [_ref()]
        hide.forget(ORG)
        return found

    monkeypatch.setattr(hide.store, "refs_for_repo", written_during)
    assert await _served([_hit()]) == [KEY]
    monkeypatch.setattr(hide.store, "refs_for_repo", read)
    assert await _served([_hit()]) == []
    assert store.repo_reads == 2


async def test_the_refs_read_runs_unseen_with_its_op_alone_in_its_log_comment(
    store: _Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The refs read covers the rows of a namespace and its derived shadow that the
    request's labels or read scope hide too, so it runs as private work: its statement
    counts in no statement total or `Server-Timing`, and its `log_comment` holds
    the op alone (`ch.op_named`), so an operator still finds it in `system.query_log`. The
    request id is in neither `log_comment` nor `query_id`, or the compute meter would count
    the read in the request's ledger row. A record it logs is held until it ends. A
    statement after the hide returns counts. Fails when the read carries the request id or
    counts, when its record is logged at once or dropped, or when the request's bag stays
    hidden past the hide."""
    import logging

    from server.core import ch, request_work

    store.refs = [_ref()]
    comments: list[str] = []
    query_ids: list[str | None] = []
    refs_for_repo = store._refs_for_repo

    async def _refs(org: str, repo_id: str, names: list[str], **kw: Any) -> RepoRefs:
        comments.append(ch.query_settings()["log_comment"])
        query_ids.append(ch.statement_settings("SELECT 1").get("query_id"))
        request_work.note_ch_summary({"read_rows": 1, "read_bytes": 100, "elapsed_ns": 1})
        logging.getLogger("server.memory.store.instructions").warning("refs past the cap")
        assert not caplog.records, "held until the read ends"
        return await refs_for_repo(org, repo_id, names, **kw)

    monkeypatch.setattr(hide.store, "refs_for_repo", _refs)
    _from()
    bag = request_work.RequestWork()
    with request_work.http_owner({}), request_work.bind(bag):
        with ch.query_tag("memory.search req-123"):
            refs = await hide.present_refs(ORG, [NS], op="memory.search")
            assert ch.query_settings()["log_comment"] == "memory.search req-123"
        request_work.note_ch_summary({"read_rows": 0, "read_bytes": 0, "elapsed_ns": 1})
    assert comments == ["memory.search"]
    assert query_ids and not any(q and "req-123" in q for q in query_ids)
    assert bag.ch_statements == 1
    assert refs.masks, "the record was held, so the read did not fail"
    assert [r.getMessage() for r in caplog.records] == ["refs past the cap"]


def test_client_mask() -> None:
    assert hide.client_mask(()) == 0
    assert hide.client_mask(["claude-code", "claude-code"]) == 1
    assert hide.client_mask(["codex", "other"]) == 2
    assert hide.client_mask(BOTH) == hide.BOTH


def test_count_stated_adds_and_leaves_zero_out() -> None:
    work: dict[str, Any] = {}
    hide.count_stated(work, 0)
    assert work == {}
    hide.count_stated(work, 2)
    hide.count_stated(work, 1)
    assert work == {"in_instruction_file_dropped": 3}


# --- the serving paths ------------------------------------------------------------------


async def test_startup_hits_use_row_hash(store: _Store) -> None:
    """A listed row (startup recall, pins) carries no leg stamp: its row's identity,
    namespace and hash name it."""
    store.refs = [_ref()]
    _from()
    row = SimpleNamespace(
        namespace=NS, agent="a", user_id="-", session_id="-", content_sha256=SHA, value="v"
    )
    listed = [SimpleNamespace(row=row, memory_key=KEY)]
    assert await hide.drop_stated(ORG, "home", listed, op="context.pack", surface="startup") == 1
    assert listed == []


async def test_for_file_rows_filtered(store: _Store, drops: list[Any]) -> None:
    store.refs = [_ref()]
    _from()
    rows = [
        {
            "namespace": NS,
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "content_sha256": sha,
        }
        for key, sha in ((KEY, SHA.encode()), ("other", SHA), (KEY, ""))
    ]
    refs = await hide.present_refs(ORG, hide.row_targets(rows), op="memory.for_file")
    kept, dropped = hide.drop_stated_rows(rows, refs)
    assert [r["memory_key"] for r in kept] == ["other", KEY] and dropped == 1
    assert drops == [("instruction_file", "for_file", 1)]
    assert hide.drop_stated_rows(rows, hide.NOTHING) == (rows, 0)


def _search_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """One real memory.search with no ClickHouse: agent `a`'s facts `KEY`, `b` and `c` in
    `NS`, by falling similarity, `KEY` at the hash `_ref()` holds."""
    from server.memory.app.search import guidance
    from server.memory.domain.search_types import SearchHit
    from tests.unit.memory_search_fakes import install_search_fakes

    env = install_search_fakes(monkeypatch)
    env.hits_by_ns[NS] = [
        SearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=f"fact about {key}",
            distance=1.0 - sim,
            rank_score=sim,
            version=1,
            identity=("a", "-", "-"),
            content_sha256=SHA if key == KEY else OLD,
        )
        for key, sim in ((KEY, 0.95), ("b", 0.9), ("c", 0.85))
    ]

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        """Each hit's current row: the version and the text its leg read."""
        return {
            k: {
                "version": 1,
                "status": "active",
                "content_sha256": SHA if k[-1] == KEY else OLD,
                "sensitivity": "",
                "tombstoned_at": None,
                "redacted_at": None,
                "expires_at": None,
                "valid_to": None,
            }
            for k in keys
        }

    monkeypatch.setattr(guidance, "guidance_heads", heads)


async def test_search_pool_leaves_out_a_stated_memory_and_the_window_refills(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hide runs on the fused pool before the window is cut: `top_k` stays full,
    and the count rides `retrieval_work`."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import handle_memory_search

    _search_env(monkeypatch)
    store.refs = [_ref()]
    body = {"org": ORG, "namespace": NS, "agent": "a", "query": "how do I format", "top_k": 2}
    body |= {"namespace_scope": "this", "auto_touch": False}

    def search() -> Any:
        return handle_memory_search(MemorySearchInput(**body))

    served = await search()
    assert [r.memory_key for r in served.results] == [KEY, "b"], "no header: unchanged"
    assert "in_instruction_file_dropped" not in served.retrieval_work
    _from()
    out = await search()
    assert [r.memory_key for r in out.results] == ["b", "c"]
    assert out.retrieval_work["in_instruction_file_dropped"] == 1


async def test_a_canonical_seated_for_its_duplicate_is_left_out(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pool holds an older duplicate of a memory the file carries: the canonical seated
    in the duplicate's slot is left out too, as the hide runs after the exchange."""
    from server.core import pg
    from server.memory import store as memory_repo
    from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
    from server.memory.app import code_link_reads
    from server.memory.app.search import assemble
    from server.memory.store.dedup import CanonicalRow, DuplicateStatus

    async def statuses(org: str, rows: list[Any], **_: Any) -> list[DuplicateStatus]:
        return [
            DuplicateStatus(
                *row,
                status="duplicate" if row.memory_key == "dup" else "active",
                canonical_id="c-1" if row.memory_key == "dup" else "",
            )
            for row in rows
        ]

    async def canonicals(org: str, nss: list[str], ids: list[str], **_: Any) -> list[Any]:
        return [
            CanonicalRow(
                namespace=NS,
                canonical_id="c-1",
                memory_key=KEY,
                memory_type="semantic",
                value='"Run make format first."',
                tags=(),
                version=1,
                session_id="-",
                user_id="-",
                source_class="asserted",
                created_at="2026-09-01 00:00:00",
                valid_at="1970-01-01 00:00:00",
                agent="a",
                content_sha256=SHA,
            )
        ]

    async def keep(hits: list[Any], *_: Any) -> list[Any]:
        return hits

    async def nothing(*_: Any) -> None:
        return None

    async def none_withheld(*_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(memory_repo, "status_by_rows", statuses)
    monkeypatch.setattr(memory_repo, "canonical_rows_by_ids", canonicals)
    monkeypatch.setattr(assemble, "annotate_pool_superseded", nothing)
    monkeypatch.setattr(assemble, "_enforce_hard_tag_filter", keep)
    monkeypatch.setattr(code_link_reads, "annotate_hits", none_withheld)

    def pool() -> SimpleNamespace:
        hits = []
        for key, sha, sim in (("dup", OLD, 0.9), ("other", OLD, 0.8)):
            hit = _MemorySearchHit(
                memory_key=key,
                memory_type="semantic",
                content_excerpt=f"about {key}",
                distance=1 - sim,
                similarity=sim,
                rank_score=sim,
                status="active",
            )
            hit._row_identity, hit._row_content_sha256 = ("a", "-", "-"), sha
            hits.append(hit)
        search = MemorySearchInput(org=ORG, namespace=NS, agent="a", query="q", top_k=3)
        return SimpleNamespace(
            input=search,
            all_hits=hits,
            actual_work={},
            namespaces=[NS],
            stale_dropped=0,
            stale_versions={},
        )

    store.refs = [_ref()]
    plain = pool()
    await assemble._drop_excluded_and_duplicates(plain)
    assert [h.memory_key for h in plain.all_hits] == [KEY, "other"], "no header: seated"
    _from()
    ctx = pool()
    await assemble._drop_excluded_and_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["other"]
    assert ctx.actual_work["duplicates_resolved"] == 1
    assert ctx.actual_work["in_instruction_file_dropped"] == 1


async def test_memory_apply_search_target_still_selects_a_stated_memory(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wide write reaches every row it matched: memory.apply's search target is no answer
    served to the agent, so a memory the file carries is still selected."""
    from server.memory import store as memory_repo
    from server.memory.api.models_apply import MemoryApplyInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.apply_ops import handle_memory_apply
    from server.memory.app.search import handle_memory_search
    from server.memory.store import MemoryRow

    _search_env(monkeypatch)

    async def get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow:
        return MemoryRow(
            memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{NS}/{key}")),
            org=ORG,
            namespace=NS,
            agent=identity.agent,
            user_id="-",
            session_id="-",
            memory_key=key,
            memory_type="semantic",
            value=f"fact about {key}",
            confidence=0.8,
            version=1,
            pinned=False,
            created_at=datetime(2026, 1, 1),
            expires_at=None,
            tags=[],
        )

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    store.refs = [_ref()]
    _from()
    query = "how do I format"
    searched = await handle_memory_search(
        MemorySearchInput(org=ORG, namespace=NS, agent="a", query=query, auto_touch=False)
    )
    assert KEY not in [r.memory_key for r in searched.results], "served: left out"
    out = await handle_memory_apply(
        MemoryApplyInput(
            org=ORG,
            namespace=NS,
            agent="a",
            target={"search": {"query": query}},
            action="delete",
            reason="cleanup",
            limit=20,
        )
    )
    assert [r.memory_key for r in out.rows] == [KEY, "b", "c"]
    assert out.truncated is False


async def test_ask_pool_searches_name_no_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """memory.ask's model never read the instruction file: the searches that fill its pool
    run as a request that names no repository."""
    from server.memory.app.ask import pipeline
    from server.memory.domain.request_repo import current_request_repo

    seen: list[str] = []

    async def search(_run: Any, **_: Any) -> tuple[bool, bool, bool]:
        seen.append(current_request_repo())
        return False, False, False

    async def keep(ranked: list[Any], _search_input: Any) -> list[Any]:
        return ranked

    async def nothing(_run: Any) -> None:
        return None

    monkeypatch.setattr(pipeline, "_retrieve", search)
    monkeypatch.setattr(pipeline, "_widen_by_question", search)
    for name in ("_order_pool", "_inject_named_evidence", "_complete_options"):
        monkeypatch.setattr(pipeline, name, nothing)
    for name in ("_complete_bridges", "_complete_facets", "_mark_definitions"):
        monkeypatch.setattr(pipeline, name, nothing)
    monkeypatch.setattr(pipeline, "_tag_belt", keep)
    monkeypatch.setattr(pipeline, "_served_pool", keep)
    _from()
    run = SimpleNamespace(
        ranked=[],
        target_k=5,
        window=5,
        search_input=SimpleNamespace(namespace=NS),
        held_out=True,
    )
    await pipeline._fill_pool(run, llm=None, llm_cheap=None, decompose=None)
    assert seen == ["", ""]
    assert current_request_repo() == REPO


async def test_tier_rows_leave_out_a_stated_memory(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory import store as memory_repo
    from server.memory.app.search import tiers

    rows = [
        SimpleNamespace(
            memory_key=key,
            memory_type="semantic",
            value=f"note {key}",
            agent="a",
            user_id="-",
            session_id="-",
            content_sha256=SHA if key == KEY else OLD,
            created_at="2026-09-12T02:00:00",
        )
        for key in (KEY, "newer")
    ]

    async def listed(identity: Any, **kw: Any) -> list[Any]:
        return rows

    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    store.refs = [_ref()]
    _from()
    inp = SimpleNamespace(
        recent_first=2, top_k=3, run_id="", org=ORG, namespace=NS, agent="*", user_id=None
    )
    work: dict[str, Any] = {}
    out, _stale = await tiers._prepend_recent([], inp, {}, work=work)
    assert [h.memory_key for h in out] == ["newer"]
    assert work == {"in_instruction_file_dropped": 1}


@pytest.mark.parametrize("pinned", [False, True], ids=["recent", "pinned_and_recent"])
async def test_startup_recall_gives_a_stated_memory_s_place_to_the_next_row(
    store: _Store, monkeypatch: pytest.MonkeyPatch, drops: list[Any], pinned: bool
) -> None:
    """A pinned memory is listed twice, pinned and recent: it is left out, and counted, once."""
    from server.memory import store as memory_repo
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    def row(key: str, sha: str) -> SimpleNamespace:
        return SimpleNamespace(
            namespace=NS,
            agent="a",
            user_id="-",
            session_id="-",
            memory_key=key,
            memory_type="semantic",
            value=f"Note {key}.",
            content_sha256=sha,
            confidence=1.0,
            pinned=pinned and key == KEY,
            valid_at=None,
            created_at=datetime(2026, 1, 1),
            status="active",
            tags=[],
        )

    async def listed(ident: Any, *, pinned_only: bool = False, **kw: Any) -> list[Any]:
        if pinned_only:
            return [row(KEY, SHA)] if pinned else []
        return [row(KEY, SHA), row("next", OLD), row("last", OLD)]

    class _DeadCH:
        def __getattr__(self, _name: str) -> Any:
            async def _boom(*a: Any, **k: Any) -> Any:
                raise RuntimeError("no ClickHouse in a unit test")

            return _boom

    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr("server.core.ch._ch", _DeadCH())
    store.refs = [_ref()]
    body = {"org": ORG, "namespace": NS, "agent": "a", "query": "", "mode": "startup", "top_k": 2}

    plain = await handle_context_pack(ContextPackInput(**body))
    assert "Note conventions/format." in plain.sections["memories"]
    assert "in_instruction_file_dropped" not in plain.section_meta["memories"]
    _from()
    out = await handle_context_pack(ContextPackInput(**body))
    memories = out.sections["memories"]
    assert "Note conventions/format." not in memories
    assert "Note next." in memories and "Note last." in memories
    assert out.section_meta["memories"]["in_instruction_file_dropped"] == 1
    assert drops == [("instruction_file", "startup", 1)]


async def test_for_file_leaves_out_a_stated_row(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import for_file as mff
    from tests.unit.test_file_rules_shared import _OwnCH, _request, _row

    ident = {"agent": "a", "user_id": "-", "session_id": "-", "version": 1}
    rows = [
        _row(KEY, "Run make format first.", content_sha256=SHA, **ident),
        _row("other", "Keep the header sorted.", content_sha256=OLD, **ident),
    ]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    monkeypatch.setattr(mff.pg, "enabled", lambda: False)
    store.refs = [_ref(namespace="session")]

    plain = await mff.handle_memory_for_file(_request(org=ORG))
    assert sorted(h.memory_key for h in plain.hits) == [KEY, "other"]
    assert "in_instruction_file_dropped" not in plain.model_dump()
    _from()
    out = await mff.handle_memory_for_file(_request(org=ORG))
    assert [h.memory_key for h in out.hits] == ["other"]
    assert "Run make format first." not in out.rendered
    assert out.in_instruction_file_dropped == 1
    assert out.model_dump()["in_instruction_file_dropped"] == 1


async def test_refs_of_a_namespace_the_caller_does_not_read_change_no_file_lookup_or_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """memory.for_file reads the repository's refs of the namespaces its rows sit in. Its
    answer, the statements, rows and bytes it counts, its ledger columns and its
    `Server-Timing` are the same with or without a ref in a namespace the caller does not
    read and a ref of another user's memory of the same key and hash in the rows'
    namespace, which the read selects, beside a ref in one it reads or none. The refs read
    counts nowhere, and the statement noted once the hide returns counts. Fails when the
    request counts the read, or none past the hide, or another user's ref hides a row."""
    from server.core import request_work
    from server.memory.app import for_file as mff
    from server.observability.event_args import request_work_columns
    from server.transport.http import server_timing_header
    from tests.unit.instruction_refs_fakes import CountedRefs, ref_row
    from tests.unit.test_file_rules_shared import _OwnCH, _request, _row

    ident = {"agent": "a", "user_id": "-", "session_id": "-", "version": 1}
    rows = [
        _row(KEY, "Run make format first.", content_sha256=SHA, **ident),
        _row("other", "Keep the header sorted.", content_sha256=OLD, **ident),
    ]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    monkeypatch.setattr(mff.pg, "enabled", lambda: False)
    refs = CountedRefs(monkeypatch, imported_by=(mff,))
    _from()
    seen: dict[tuple[int, int], tuple[Any, ...]] = {}
    for shown in ([], [ref_row("session", KEY, sha8=SHA[:8])]):
        theirs = replace(
            ref_row("session", KEY, sha8=SHA[:8]),
            user_id="bob",
            memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, "session/bob")),
        )
        for hidden in ([], [ref_row("platform", KEY, sha8=SHA[:8]), theirs]):
            refs.hold(*shown, *hidden)
            bag = request_work.RequestWork()
            with request_work.http_owner({}), request_work.bind(bag):
                out = await mff.handle_memory_for_file(_request(org=ORG))
                header = server_timing_header(0, 0, narrowed=False)
            answer = (
                [h.memory_key for h in out.hits],
                out.rendered,
                out.in_instruction_file_dropped,
            )
            work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
            assert (work, refs.served) == ((1, 0, 0), 1), (shown, hidden)
            seen[(len(shown), int(bool(hidden)))] = (
                answer,
                work,
                request_work_columns(bag),
                header,
            )
    assert seen[(0, 0)] == seen[(0, 1)]
    assert seen[(1, 0)] == seen[(1, 1)]
    assert (seen[(0, 0)][0][0], seen[(1, 0)][0][0]) == ([KEY, "other"], ["other"])
