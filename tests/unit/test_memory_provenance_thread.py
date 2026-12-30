"""memory.provenance offers a live transcript link, and its title, only for a conversation
that is still retained where the caller's read scope and session reach read it: a deleted
or erased thread's tombstoned rows count for nothing. It names the kind of a source as
`memory.proposals` does: one classifier reads the trace for both. It lists a link only
beside the item at its other end."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.errors import BackendTimeoutError, BackendUnavailableError
from server.core.label_scope import LabelScope
from server.core.naming import is_reserved_name, shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.knowledge.app import conversations as conversations_app
from server.knowledge.domain.session_reach import Reach
from server.memory.api.models_lifecycle import MemoryProvenanceInput
from server.memory.app import evidence_reads as evidence_reads
from server.memory.app import link_ends, proposal_sources
from server.memory.store.reads import HiddenKeys
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.memory_store import seed_summary_sources
from tests.unit.session_reach_fakes import everyone, mine_only

_CANDIDATE = "0b7e4a52-6a39-4d0c-9c1e-3f1f5a8d2e11"
# One trace a row of the classifier's table, with the kind both ops answer for it.
_TRACES = {
    "": "manual",
    "conversation:t-1": "conversation",
    f"learning:{_CANDIDATE}": "learning",
    "run:r-1": "run",
    "contrast:s-bad<s-good": "contrast",
    "curated_doc://team/runbook.md#Deploys": "document",
    "extract:batch-4": "extracted",
    "pipeline:set_from_messages": "extracted",
    "observe.record": "observed",
    "consolidate.dense": "consolidated",
    "memory.consolidate": "consolidated",
    "profile.fold:preferences": "consolidated",
    "myapp://finding/detected": "app",
    "memory:team-a/deploy/window": "memory",
    "decision": "other",
}


class _CH:
    """Answers the thread read with the live threads in reach alone, and every other read
    with nothing. `live` threads hold a turn the caller wrote; `theirs` hold only another
    member's turns, read only where the caller reads every session."""

    def __init__(self, live: tuple[str, ...] = (), theirs: tuple[str, ...] = ()) -> None:
        self.live, self.theirs = live, theirs
        self.sql: list[str] = []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.sql.append(sql)
        if "FROM loom.conversation_threads" in sql:
            return {"title": "the chat"}
        return None

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sql.append(sql)
        if "FROM loom.conversations" in sql:
            assert "tombstoned_at IS NULL" in sql and "{reach_writers:Array(String)}" in sql
            every = "n" in params["reach_everyone"]
            return [
                {"thread_id": t}
                for t in params["tids"]
                if t in self.live or (every and t in self.theirs)
            ]
        return []


@pytest.fixture
def provenance(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Runs memory.provenance for a row with `trace` on `ch` under `scope`."""

    async def read(
        ch: _CH,
        trace: str,
        scope: ReadFilters = WHOLE_NAMESPACE,
        reach: Callable[[str], Reach] = everyone,
        **row: Any,
    ) -> Any:
        async def _row(*_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(source_trace=trace, source_resource_id="", **row)

        async def _reach(org: str, namespaces: list[str]) -> Reach:
            return reach(*namespaces)

        monkeypatch.setattr(conversations_app, "session_reach", _reach)
        monkeypatch.setattr("server.memory.store.get_by_key", _row)
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        monkeypatch.setattr("server.tasks.app.run.get_client", lambda: ch)
        monkeypatch.setattr("server.core.pg.enabled", lambda: False)
        monkeypatch.setattr(evidence_reads, "request_scope", lambda: scope)
        return await evidence_reads.handle_memory_provenance(
            MemoryProvenanceInput(org="o", namespace="n", agent="a", memory_key="k")
        )

    return read


async def test_an_erased_thread_is_not_live_and_withholds_its_title(provenance: Any) -> None:
    ch = _CH()
    out = await provenance(ch, "conversation:t-1")
    assert out.found and out.source_kind == "conversation" and out.thread_id == "t-1"
    assert out.thread_exists is False and out.thread_title == ""
    assert not any("FROM loom.conversation_threads" in sql for sql in ch.sql)

    out = await provenance(_CH(live=("t-1",)), "conversation:t-1")
    assert out.thread_exists is True and out.thread_title == "the chat"


@pytest.mark.parametrize(
    "scope",
    [
        ReadFilters(scope="own_user", user_id="u", session_id=None),
        ReadFilters(scope="own_session", user_id="u", session_id="s1"),
    ],
)
async def test_a_thread_outside_the_callers_read_scope_is_not_live(
    provenance: Any, scope: ReadFilters
) -> None:
    """Fails when the transcript link of a conversation is live for a token narrowed to
    one user or to one session, which `conversation.get` refuses, or when such a token
    sends the thread read."""
    ch = _CH(live=("t-1",))
    out = await provenance(ch, "conversation:t-1", scope)
    assert out.thread_exists is False and out.thread_title == ""
    assert not any("FROM loom.conversations" in sql for sql in ch.sql)


async def test_a_thread_outside_the_callers_session_reach_is_not_live(provenance: Any) -> None:
    """Fails when the transcript link, or the title, of a conversation is served to a
    caller whose session reach holds none of its turns, which `conversation.get` answers
    as missing, or when an unread namespace directory fails the read, makes it live or
    goes unnoted in `degraded`."""
    out = await provenance(_CH(theirs=("t-1",)), "conversation:t-1", reach=mine_only)
    assert out.found and out.thread_exists is False and out.thread_title == ""
    out = await provenance(_CH(theirs=("t-1",)), "conversation:t-1")
    assert out.thread_exists is True and out.thread_title == "the chat"

    def unread(_namespace: str) -> Reach:
        raise BackendUnavailableError("the namespace directory could not be read")

    ch = _CH(live=("t-1",))
    degradations.begin()
    out = await provenance(ch, "conversation:t-1", reach=unread)
    assert out.found and out.thread_exists is False and out.thread_title == ""
    assert not any("FROM loom.conversations" in sql for sql in ch.sql)
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "memory.provenance: thread_unread"
    ]


class _SlowTurns(_CH):
    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        if "FROM loom.conversations" in sql:
            raise BackendTimeoutError("read timed out", statement_class="read", timeout_s=30)
        return await super().query_all(sql, params)


class _SlowTitle(_CH):
    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        if "FROM loom.conversation_threads" in sql:
            raise BackendTimeoutError("read timed out", statement_class="read", timeout_s=30)
        return await super().query_one(sql, params)


@pytest.mark.parametrize("slow", [_SlowTurns, _SlowTitle])
async def test_a_failed_thread_read_is_noted_and_not_live(provenance: Any, slow: type[_CH]) -> None:
    """Fails when a read of the thread's turns or of its title that runs past its
    deadline fails `memory.provenance`, makes the link live or goes unnoted in
    `degraded`: the rest of the answer is served."""
    degradations.begin()
    out = await provenance(slow(live=("t-1",)), "conversation:t-1")
    assert out.found and out.source_kind == "conversation" and out.thread_id == "t-1"
    assert out.thread_exists is False and out.thread_title == ""
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "memory.provenance: thread_unread"
    ]


async def test_provenance_and_the_listing_answer_the_same_kind(provenance: Any) -> None:
    """Fails when `memory.provenance` or `memory.proposals` holds a mapping of its own
    from a trace to a kind: the two would name one source differently."""
    for trace, kind in _TRACES.items():
        ch = _CH()
        served = await provenance(ch, trace)
        [listed] = await proposal_sources.sources("o", "n", [("", trace)], WHOLE_NAMESPACE)
        assert (served.source_kind, listed.kind) == (kind, kind), trace
    labels = {
        "": "Added manually",
        "run:r-1": "From a run",
        "myapp://finding/detected": "myapp · finding/detected",
        "memory:team-a/deploy/window": "From team-a · deploy/window",
        "decision": "decision",
    }
    for trace, label in labels.items():
        assert (await provenance(_CH(), trace)).source_label == label


_SOURCE_ID = "6f1c2a9e-0d4b-4e8a-9b7c-2a1d3e4f5a6b"


async def test_a_copy_names_the_namespace_and_key_it_was_copied_from(
    provenance: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the namespace, id and key a copy's lineage stores are not served to a
    reader of the source namespace, or when the label claims the copy for the live
    version: a later write to the key keeps the lineage under its own trace."""
    asked: list[tuple[str, str, str]] = []

    async def _source(memory_id: str, *, org: str, namespace: str, **_: Any) -> Any:
        asked.append((org, namespace, memory_id))
        return SimpleNamespace(memory_key="release-process")

    monkeypatch.setattr("server.memory.store.get_by_id", _source)
    lineage = {
        "cross_promoted_from_namespace": "team-a",
        "cross_promoted_from_memory_id": _SOURCE_ID,
    }
    out = await provenance(_CH(), "", **lineage)
    assert out.source_kind == "manual" and out.source_label == "Added manually"
    assert (out.copied_from_namespace, out.copied_from_memory_id, out.copied_from_key) == (
        "team-a",
        _SOURCE_ID,
        "release-process",
    )
    assert asked == [("o", "team-a", _SOURCE_ID)]

    rewritten = await provenance(_CH(), "conversation:t-1", **lineage)
    assert rewritten.source_label == "From a conversation"
    assert rewritten.copied_from_namespace == "team-a"

    plain = await provenance(_CH(), "")
    assert plain.source_label == "Added manually" and plain.copied_from_namespace == ""
    assert len(asked) == 2


async def test_a_copys_source_is_named_only_to_a_reader_of_its_namespace(
    provenance: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy's source namespace, its id or its key is served to a caller who may
    not read that namespace: a restricted namespace is answered to anyone else as a name
    that does not exist. A `memory:` trace is the writer's own text, served as written, so
    its label is read from that text with no check."""
    checked: list[tuple[str, str, str]] = []

    async def _reads(org: str, namespace: str, *, op: str, transport: str) -> bool:
        checked.append((namespace, op, transport))
        return False

    async def _never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the source was read")

    monkeypatch.setattr(evidence_reads, "reads_named_namespace", _reads)
    monkeypatch.setattr("server.memory.store.get_by_id", _never)
    out = await provenance(
        _CH(),
        "memory:secret/plan",
        cross_promoted_from_namespace="restricted",
        cross_promoted_from_memory_id=_SOURCE_ID,
    )
    assert out.source_kind == "memory" and out.source_label == "From secret · plan"
    assert (out.copied_from_namespace, out.copied_from_memory_id, out.copied_from_key) == (
        "",
        "",
        "",
    )
    assert checked == [("restricted", "memory.provenance", "provenance")]


async def test_a_failed_read_of_a_copys_source_is_noted_and_names_nothing(
    provenance: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read of a copy's source that runs past its deadline fails
    `memory.provenance`, names the source or goes unnoted in `degraded`: the rest of the
    answer is served."""

    async def _slow(*_a: Any, **_k: Any) -> Any:
        raise BackendTimeoutError("read timed out", statement_class="read", timeout_s=30)

    monkeypatch.setattr("server.memory.store.get_by_id", _slow)
    degradations.begin()
    out = await provenance(
        _CH(live=("t-1",)),
        "conversation:t-1",
        cross_promoted_from_namespace="team-a",
        cross_promoted_from_memory_id=_SOURCE_ID,
    )
    assert out.found and out.thread_exists is True and out.source_label == "From a conversation"
    assert (out.copied_from_namespace, out.copied_from_memory_id, out.copied_from_key) == (
        "",
        "",
        "",
    )
    assert [n.split(" (")[0] for n in degradations.current()] == [
        "memory.provenance: copied_unread"
    ]


class _Linked(_CH):
    """Answers the link read with `rows`, newest first as the statement orders them, from
    past the cursor it names, at most its limit."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        super().__init__()
        self.rows = rows
        self.reads: list[tuple[Any, int]] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        if "FROM loom.operator_edges" not in sql:
            return await super().query_all(sql, params)
        names = ("c_at", "c_from", "c_to", "c_rel", "c_by")
        after = tuple(params[n] for n in names) if "c_at" in params else None
        limit = int(params.get("lim", len(self.rows)))
        self.reads.append((after, limit))
        past = [r for r in self.rows if after is None or evidence_reads._link_row_at(r) < after]
        return past[:limit]


def _link(other: str, day: int, *, out: bool = True) -> dict[str, Any]:
    """A link between `k` and `other`, out of `k` or into it, written on `day`."""
    return {
        "from_key": "k" if out else other,
        "to_key": other if out else "k",
        "relation": "supports",
        "label": "",
        "explanation": f"why {other}",
        "evidence": [f"seen in {other}"],
        "confidence": 1.0,
        "author": "u",
        "run_id": "-",
        "written_at": f"2026-09-{day:02} 08:00:00",
    }


class _Judge:
    """The label judge's answer for some link ends (`reads.hidden_keys`): it hides
    `hidden`, and live rows hold `live`; and, unless `digests` is False, the session digest
    read (`link_ends.withheld_digests`): the digests of `withheld`'s sessions are not proved
    inside the read scope it names, which `scopes` records. `fail` raises from the label
    judge, as a read past its row bound does."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        hidden: tuple[str, ...] = (),
        live: tuple[str, ...] = (),
        withheld: tuple[str, ...] = (),
        digests: bool = True,
    ) -> None:
        self.hidden, self.live, self.withheld = set(hidden), set(live), set(withheld)
        self.scopes: list[ReadFilters] = []
        self.fail: Exception | None = None
        monkeypatch.setattr("server.memory.store.hidden_keys", self.hidden_keys)
        if digests:
            monkeypatch.setattr(link_ends, "withheld_digests", self.withheld_digests)

    async def hidden_keys(self, _org: str, _ns: str, keys: Any, **_: Any) -> HiddenKeys:
        if self.fail is not None:
            raise self.fail
        return HiddenKeys(set(keys) & self.hidden, set(keys) & self.live)

    async def withheld_digests(
        self, _org: str, _ns: str, keys: Any, *, scope: ReadFilters = WHOLE_NAMESPACE
    ) -> set[str]:
        self.scopes.append(scope)
        return {k for k in keys if k.startswith("summary:")} & self.withheld


def _held_in_scope(
    monkeypatch: pytest.MonkeyPatch, holders: dict[str, str]
) -> list[tuple[list[str], ReadFilters]]:
    """The read of the keys a live row inside a narrowed read scope holds
    (`reads.keys_held_in_scope`): a key is held by a row of the user `holders` names.
    Answers the keys and scope each read names."""
    asked: list[tuple[list[str], ReadFilters]] = []

    async def keys_held_in_scope(
        _org: str, _ns: str, keys: Any, *, scope: ReadFilters, **_: Any
    ) -> set[str]:
        asked.append((sorted(keys), scope))
        return {k for k in keys if holders.get(k) == scope.user_id}

    monkeypatch.setattr("server.memory.store.keys_held_in_scope", keys_held_in_scope)
    return asked


async def test_a_link_is_listed_only_beside_the_item_at_its_other_end(
    provenance: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.provenance lists a link read by namespace name alone: the key at
    its other end, one whose rows the caller does not read (a labelled key of a label set
    it does not hold among them), would be served with the link's explanation and
    evidence. Fails too when the list is cut before those links are dropped: it would hold
    fewer links than the caller reads, and its length would count the hidden links among
    the newest."""
    rows = [
        _link("secret1", 14),
        _link("secret2", 13, out=False),
        _link("plan", 12),
        _link("notes", 11, out=False),
    ]
    _Judge(monkeypatch, hidden=("secret1", "secret2"), live=("plan", "notes"))
    monkeypatch.setattr(evidence_reads, "PROVENANCE_LINKS", 2)
    ch = _Linked(rows)
    out = await provenance(ch, "")
    assert [(link.direction, link.memory_key, link.evidence) for link in out.links] == [
        ("out", "plan", ["seen in plan"]),
        ("in", "notes", ["seen in notes"]),
    ]
    # One past its limit, then on from the last link it read, twice as many, until it holds
    # one past its limit or the links end.
    assert ch.reads == [(None, 3), (("2026-09-12 08:00:00", "k", "plan", "supports", "u"), 6)]


NARROWED = [
    ReadFilters(scope="own_user", user_id="u1", session_id=None),
    ReadFilters(scope="own_session", user_id="u1", session_id="s1"),
]


@pytest.mark.parametrize("scope", [*NARROWED, WHOLE_NAMESPACE])
async def test_a_narrowed_caller_sees_a_link_only_beside_a_key_it_reads_a_row_of(
    provenance: Any, monkeypatch: pytest.MonkeyPatch, scope: ReadFilters
) -> None:
    """Fails when a token narrowed to one user or one session is served a link to a key
    only another user holds: the label judge (`link_ends.judged_ends`) reads every
    writer's rows, so it would serve that key's name with the link's explanation and
    evidence. One read of the live rows in the read scope judges every end, those the label
    judge hides too, so what it sends does not depend on them, and a link the label judge
    hides stays out whatever that read answers; a request that reads the whole namespace
    sends none."""
    rows = [_link("theirs", 13), _link("mine", 12, out=False), _link("secret", 11)]
    _Judge(monkeypatch, hidden=("secret",), live=("theirs", "mine", "secret"))
    asked = _held_in_scope(monkeypatch, {"mine": "u1", "theirs": "u2", "secret": "u1"})
    out = await provenance(_Linked(rows), "", scope)
    listed = [(link.direction, link.memory_key) for link in out.links]
    if scope.narrowed:
        assert listed == [("in", "mine")]
        assert asked == [(["mine", "secret", "theirs"], scope)]
    else:
        assert listed == [("out", "theirs"), ("in", "mine")]
        assert asked == []


@pytest.mark.parametrize("scope", [*NARROWED, WHOLE_NAMESPACE])
async def test_a_link_to_a_session_digest_is_listed_while_the_digest_is_served(
    provenance: Any, monkeypatch: pytest.MonkeyPatch, scope: ReadFilters
) -> None:
    """A link to a session digest key no live memory row holds (`summary:<session>`) names
    the session's digest. Fails when a narrowed caller is not listed such a link while the
    session's latest digest is proved inside its read scope, since no memory row holds the
    key, or when the digest read is not handed the caller's read scope (the digest read
    itself: `test_a_narrowed_caller_is_listed_the_digests_of_its_own_sessions_alone`). A
    digest key a live row holds is judged as any key."""
    rows = [
        _link("summary:s1", 14),
        _link("summary:s2", 13),
        _link("summary:s3", 12, out=False),
    ]
    judge = _Judge(monkeypatch, live=("summary:s3",), withheld=("summary:s2",))
    _held_in_scope(monkeypatch, {"summary:s3": "u2"})
    out = await provenance(_Linked(rows), "", scope)
    listed = [link.memory_key for link in out.links]
    assert listed == (["summary:s1"] if scope.narrowed else ["summary:s1", "summary:s3"])
    assert judge.scopes == [scope]


@pytest.mark.parametrize("past", ["page scan", "label rows"])
async def test_links_past_a_scan_budget_are_left_out_and_noted(
    provenance: Any, monkeypatch: pytest.MonkeyPatch, past: str
) -> None:
    """Fails when links that cannot all be judged fail the whole of memory.provenance, or
    are served unjudged: past the page's scan budget (`filled_pages._PAGE_SCAN_MAX`), or
    when the label judge reads past its row bound. The answer is served with no link, and
    `degraded` names `links_unread`."""
    rows = [_link(f"secret{i}", 20 - i) for i in range(4)]
    judge = _Judge(monkeypatch, hidden=tuple(f"secret{i}" for i in range(4)))
    if past == "page scan":
        monkeypatch.setattr(evidence_reads, "PROVENANCE_LINKS", 1)
        monkeypatch.setattr("server.memory.app.filled_pages._PAGE_SCAN_MAX", 2)
    else:
        judge.fail = RuntimeError("a slice of keys answered more than 20000 rows")
    degradations.begin()
    out = await provenance(_Linked(rows), "conversation:t-1")
    assert out.found and out.source_kind == "conversation" and out.links == []
    assert [n.split(" (")[0] for n in degradations.current()] == ["memory.provenance: links_unread"]


@pytest.mark.parametrize(
    ("scope", "kept"),
    [
        (NARROWED[0], ["summary:s1", "summary:s2"]),
        (NARROWED[1], ["summary:s1"]),
        (WHOLE_NAMESPACE, ["summary:s1", "summary:s2", "summary:s3"]),
    ],
)
async def test_a_narrowed_caller_is_listed_the_digests_of_its_own_sessions_alone(
    provenance: Any,
    monkeypatch: pytest.MonkeyPatch,
    no_blacklisted_values: None,
    scope: ReadFilters,
    kept: list[str],
) -> None:
    """The digest read itself (`link_ends.withheld_digests`) over u1's sessions s1 and s2
    and u2's session s3, each with a proved digest. Fails when the read leaves out the
    caller's read scope: a token narrowed to u1 would be listed the link to u2's session,
    and one narrowed to u1's session s1 the link to u1's other session too, each naming a
    session whose digest `memory.digests` does not list it."""
    digests = [
        {"org": "o", "namespace": "n", "agent": "a", "user_id": user, "session_id": session}
        | {"summary_text": f"what {session} settled", "derived_from": [f"source-{session}"]}
        for user, session in (("u1", "s1"), ("u1", "s2"), ("u2", "s3"))
    ]
    seed_summary_sources(monkeypatch, digests)
    _Judge(monkeypatch, digests=False)
    _held_in_scope(monkeypatch, {})

    class _Digests(_Linked):
        """Answers the digest read with the digests of the sessions it names, inside the
        read scope its parameters bind (`scope_uid`, `scope_sid`)."""

        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
            if "loom.session_summaries" not in sql:
                return await super().query_all(sql, params, **kw)
            named = {
                s for name, part in params.items() if name.startswith("sessions") for s in part
            }
            return [
                d
                for d in digests
                if d["session_id"] in named
                and ("scope_uid" not in params or d["user_id"] == params["scope_uid"])
                and ("scope_sid" not in params or d["session_id"] == params["scope_sid"])
            ]

    ch = _Digests([_link(f"summary:s{i}", 20 - i) for i in (1, 2, 3)])
    monkeypatch.setattr(link_ends, "get_client", lambda: ch)
    out = await provenance(ch, "", scope)
    assert [link.memory_key for link in out.links] == kept


_ROW_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " content_sha256, version, created_at, tombstoned_at, status, label_set_id"
)


def _stored(
    key: str,
    user: str,
    *,
    status: str = "active",
    deleted: bool = False,
    namespace: str = "n",
    label_set_id: int = 0,
) -> str:
    """A row of `namespace` at `key` that `user` wrote, of `status`, deleted or live, under
    the label set `label_set_id`."""
    gone = "'2026-09-02 08:00:00'" if deleted else "NULL"
    return (
        f"('o', '{namespace}', 'a', '{user}', '-', '{key}', generateUUIDv4(), 'semantic',"
        f" '\"{key}\"', '{'0' * 64}', 1, '2026-09-01 08:00:00', {gone}, '{status}',"
        f" {label_set_id})"
    )


def _memory(*rows: str) -> LocalCH:
    """The memory table on clickhouse-local, holding `rows`."""
    return LocalCH(
        ddl("memory"), f"INSERT INTO loom.memory ({_ROW_COLUMNS}) VALUES " + ", ".join(rows)
    )


class _OnMemory(_Linked):
    """`_Linked`, whose reads of the memory table run on clickhouse-local over `memory`."""

    def __init__(self, rows: list[dict[str, Any]], memory: LocalCH) -> None:
        super().__init__(rows)
        self.memory = memory

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        if "FROM loom.memory FINAL" in sql:
            return list(await self.memory.query_all(sql, params))
        return await super().query_all(sql, params, **kw)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope", "listed"),
    [
        (NARROWED[0], ["old", "mine"]),
        (WHOLE_NAMESPACE, ["old", "theirs", "gone", "mine"]),
    ],
)
async def test_a_narrowed_caller_is_listed_the_link_to_its_own_superseded_key(
    provenance: Any, scope: ReadFilters, listed: list[str]
) -> None:
    """`k` supersedes u1's earlier key `old`, whose row is live and superseded. Fails when
    the read of the keys a row inside a narrowed read scope holds counts only the rows a
    read serves (active or conflicted, current): a token narrowed to u1 would not be
    listed the `supersedes` link to its own row, which a whole-namespace token is listed,
    since the label judge reads a key as live whatever its status. A key only u2 holds, and
    one whose only row of u1's is deleted, are listed to the whole namespace alone. On
    clickhouse-local against the production table."""
    memory = _memory(
        _stored("old", "u1", status="superseded"),
        _stored("theirs", "u2"),
        _stored("gone", "u1", deleted=True),
        _stored("mine", "u1"),
    )
    rows = [_link("old", 14), _link("theirs", 13), _link("gone", 12), _link("mine", 11)]
    rows[0]["relation"] = "supersedes"
    out = await provenance(_OnMemory(rows, memory), "", scope)
    assert [link.memory_key for link in out.links] == listed


# The label sets of the shadow a token reads, and one it does not.
READ_SET, HIDDEN_SET = 7, 8


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize(
    ("scope", "listed"), [(NARROWED[0], ["mine"]), (WHOLE_NAMESPACE, ["x", "mine"])]
)
async def test_a_narrowed_caller_is_not_listed_a_link_to_its_own_row_its_labels_hide(
    provenance: Any, monkeypatch: pytest.MonkeyPatch, scope: ReadFilters, listed: list[str]
) -> None:
    """u1 holds a live row at `x` in the derived shadow under a label set the token does not
    read, and u2 one in the namespace that it reads, so the label judge serves `x`. Fails
    when the read of the keys a row inside a narrowed read scope holds counts a row the
    label scope hides: a token narrowed to u1, whose only row at `x` it may not read, would
    be listed the link to `x` with its explanation and evidence, which the whole namespace
    is listed through u2's row. On clickhouse-local against the production table."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        readable = [t for t in targets or () if not is_reserved_name(t)]
        return LabelScope(targets=targets, shadows={shadow_of(t): (READ_SET,) for t in readable})

    monkeypatch.setattr(label_scope, "_loader", load)
    memory = _memory(
        _stored("x", "u1", namespace=shadow_of("n"), label_set_id=HIDDEN_SET),
        _stored("x", "u2"),
        _stored("mine", "u1", namespace=shadow_of("n"), label_set_id=READ_SET),
    )
    rows = [_link("x", 14), _link("mine", 13)]
    out = await provenance(_OnMemory(rows, memory), "", scope)
    assert [link.memory_key for link in out.links] == listed
