"""A hold's counts, and the hold fields of a source read, against a document the caller is
not served: one stored in the namespace with a removal entry the caller does not hold, and
one in the namespace's derived shadow under a label set the caller does not read.

Each case runs the same request in two worlds that differ only by that document (and the
records that wait on it). A hold's answer is the record of what it keeps and of what its
release lets run, every document of the namespace counted: a caller whose labels hide
nothing there is answered its counts whole, any other caller none of them, so the answer
is the same in both worlds. A shadow's document whose label set the caller's scope does
not read, loaded or not, is counted for no reader; a request with no caller (auth off) has
no reader to hide it from and counts it. A source read counts the held documents the
caller is served.

A hold op's audit row records its counts over every document whoever sends the op, and
`audit.list` and `erasure.export` serve each count only to a reader whose labels hide no
row it counts, so a row a partial reader reads is the same in both worlds.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Callable, Collection
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import context as auth_context
from server.auth.namespace_labels import LabelStateUnavailable
from server.code.app.repo_scope import Repository
from server.code.domain.index.repo_documents import address, repo_id
from server.code.domain.index.repos import RegistryUnread
from server.core import diagnostics, label_scope, leases, naming, request_work
from server.core.errors import (
    BadConfigError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import LabelScope
from server.erasure.app import handlers as erasure_handlers
from server.erasure.domain.failure_reason import caller_audit_subject
from server.insights.app import audit as audit_app
from server.insights.store.audit import AuditRow
from server.knowledge.api.models_legal_holds import (
    HoldTargetInput,
    KnowledgeLegalHoldGetInput,
    KnowledgeLegalHoldListInput,
    KnowledgeLegalHoldPlaceInput,
    KnowledgeLegalHoldReleaseInput,
    KnowledgeLegalHoldUpdateInput,
)
from server.knowledge.app import legal_holds, revocation_purge, source_governance
from server.knowledge.domain.legal_holds import (
    HOLD_TARGETS_MIGRATION,
    Target,
    target_key,
    would_run_sha256,
)
from server.knowledge.domain.served_counts import NO_COUNTS, AuditCounts
from server.knowledge.store import legal_holds as store
from server.observability import degradations
from tests.unit.legal_holds_fake import ADMIN, NS, ORG, HoldsWorld, _counted
from tests.unit.legal_holds_fake import world as world  # the fixture

SHADOW = naming.shadow_of(NS)
OTHER = "other"
# A removal entry of the namespace that lapsed, which the partial reader does not hold.
ENTRY = "hr#1:everyone"
HIDDEN = "docs://a/hidden"
# A repository with no document in the namespace until a test stores one.
RID = repo_id("https://git.example/acme/handbook.git", "acme/handbook")

# The statements that count what a hold keeps or what its release lets run: a caller whose
# counts are withheld sends none of them.
COUNTING = frozenset(
    {
        "source_combos",
        "page_source_combos",
        "repository_counts",
        "page_repository_counts",
        "document_rows",
        "let_go",
        "would_run_counts",
        "would_run_addresses",
        "still_held_addresses",
        "still_held_wait_addresses",
        "deferred_counts",
        "deferred_on_document_targets",
        "removal_effects",
        "waiting_erasure_counts",
        "would_run_erasures",
        "hold_conflicts",
    }
)

# The label state each kind of caller reads under: the same in both worlds.
SCOPES: dict[str, dict[str, Any]] = {
    # A lapsed removal of the namespace the caller does not hold.
    "removal": {"unheld": {NS: (ENTRY,)}},
    # A label set of the namespace's shadow the caller does not read.
    "shadow": {"loaded": {SHADOW: frozenset({7})}},
}


def _install(monkeypatch: pytest.MonkeyPatch, kind: str | None) -> None:
    """The request's caller and its label scope: a partial reader of `kind`, or (None)
    one who reads every row of the namespace and its shadow."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        names = tuple(targets or ())
        if kind is None:
            return LabelScope(
                targets=names, shadows={SHADOW: (7,)}, loaded={SHADOW: frozenset({7})}
            )
        return LabelScope(targets=names, **SCOPES[kind])

    async def labelled(org: str) -> bool:
        return True

    monkeypatch.setattr(label_scope, "_loader", loader)
    monkeypatch.setattr(label_scope, "_labels_possible", labelled)
    monkeypatch.setattr(auth_context, "current_auth", lambda: SimpleNamespace(org=ORG))


def _shadow_served(scope: LabelScope | None, label_set: int | None) -> bool:
    """Whether a waiting row counts under `scope`, as `store._served_waits` judges it: a
    namespace's row (`label_set` None) always, a shadow's where the scope reads the label
    set of its document's head."""
    return label_set is None or scope is None or label_set in scope.shadows.get(SHADOW, ())


@pytest.fixture
def corpus(world: HoldsWorld, monkeypatch: pytest.MonkeyPatch) -> HoldsWorld:
    """H-7 over sources a and b and a document, on a namespace where nothing waits on an
    erasure yet. `world.waits` holds each waiting row with the label set of its shadow
    document (None for the namespace's own)."""
    world.source("a")
    world.source("b")
    for n in range(3):
        world.doc(f"docs://a/{n}", "a", title=f"A {n}")
    world.doc("docs://b/0", "b", title="B 0")
    world.seed(7, ("source", "a"), ("source", "b"), ("document", HIDDEN))
    world.defer("docs://a/0", "a", "retention")
    world.waits = []  # type: ignore[attr-defined]

    async def waiting(
        org: str, namespaces: Any, *, scope: LabelScope | None, **_: Any
    ) -> list[Any]:
        waits = world.waits  # type: ignore[attr-defined]
        return [w for w, label_set in waits if _shadow_served(scope, label_set)]

    async def finishing(
        org: str, ns: str, no: int, gone: Any, *, scope: LabelScope | None, **_: Any
    ) -> list[Any]:
        rows = await waiting(org, [ns], scope=scope)
        return [(w[1], w[2], w[6], 99) for w in rows]

    async def conflicts(org: str, targets: Any) -> dict[Any, Any]:
        return {}

    async def still_waiting(*_: Any, **__: Any) -> list[str]:
        return []

    monkeypatch.setattr(
        store, "waiting_erasure_counts", _counted(world, "waiting_erasure_counts", waiting)
    )
    monkeypatch.setattr(
        store, "would_run_erasures", _counted(world, "would_run_erasures", finishing)
    )
    monkeypatch.setattr(
        source_governance, "hold_conflicts", _counted(world, "hold_conflicts", conflicts)
    )
    monkeypatch.setattr(
        store,
        "still_held_wait_addresses",
        _counted(world, "still_held_wait_addresses", still_waiting),
    )
    return world


def _hide(w: HoldsWorld, kind: str) -> None:
    """The second world: one held document the caller is not served, and what waits on
    it."""
    if kind == "removal":
        w.doc(HIDDEN, "a", title="Hidden", reach_removed=[ENTRY])
        w.defer(HIDDEN, "a", "retention")
    else:
        # A waiting erasure's row in the shadow, on a document of set 7, counts under the
        # namespace.
        w.waits.append(((NS, "e-1", "", "a", "", "", 1, 0), 7))  # type: ignore[attr-defined]


def _body(op: str) -> Any:
    """The input of `op` on H-7: a dry run of a placement over source a, of the removal of
    source b and of the release."""
    src = HoldTargetInput(kind="source", value="b")
    bodies: dict[str, Callable[[], Any]] = {
        "get": lambda: KnowledgeLegalHoldGetInput(
            org=ORG, namespace=NS, hold_id="H-7", documents=True
        ),
        "list": lambda: KnowledgeLegalHoldListInput(org=ORG, namespace=NS),
        "place": lambda: KnowledgeLegalHoldPlaceInput(
            org=ORG,
            namespace=NS,
            reason="Matter",
            targets=[HoldTargetInput(kind="source", value="a")],
            dry_run=True,
        ),
        "update": lambda: KnowledgeLegalHoldUpdateInput(
            org=ORG, namespace=NS, hold_id="H-7", remove_targets=[src], dry_run=True
        ),
        "release": lambda: KnowledgeLegalHoldReleaseInput(
            org=ORG, namespace=NS, hold_id="H-7", dry_run=True
        ),
    }
    return bodies[op]()


def _run(op: str) -> dict[str, Any]:
    """The answer of `op` on H-7, dumped as the wire carries it."""

    async def call() -> Any:
        handler = getattr(legal_holds, f"handle_knowledge_legal_hold_{op}")
        return (await handler(_body(op))).model_dump()

    return asyncio.run(call())


def _holds(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return answer["holds"] if "holds" in answer else [answer["hold"]]


OPS = ("get", "list", "place", "update", "release")


@pytest.mark.parametrize("kind", sorted(SCOPES))
@pytest.mark.parametrize("op", OPS)
def test_a_hold_answer_tells_nothing_of_a_held_document_the_caller_is_not_served(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str, kind: str
) -> None:
    """Fails when a hold's answer to a caller whose labels hide a document of the
    namespace differs with that document: its coverage, its deferred deletions, its
    waiting erasures, its documents page, what a release or a removal lets run, or the
    hash a confirm sends."""
    _install(monkeypatch, kind)
    without = _run(op)
    _hide(corpus, kind)
    assert _run(op) == without
    for hold in _holds(without):
        assert hold["counts_withheld"] is True
        assert hold["documents"] is None and hold["deferred_deletions"] is None
        assert hold["waiting_erasures"] is None and hold["conflicts"] is None
        assert {c["documents"] for c in hold["coverage"]} == {None}
    if "would_run" in without:
        run = without["would_run"]
        assert run["counts_withheld"] is True and run["documents_let_go"] is None
        assert run["deferred_deletions"] is None and run["erasures"] is None


def test_a_document_target_the_caller_is_not_served_reads_as_no_row(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hold names the title of a document target whose head the caller's
    labels hide, or lists the document: it reads as an address with no row."""
    _install(monkeypatch, "removal")
    _hide(corpus, "removal")
    got = _run("get")
    assert [t["title"] for t in got["hold"]["targets"] if t["kind"] == "document"] == [None]
    assert HIDDEN not in [d["source_uri"] for d in got["documents"]]


@pytest.mark.parametrize("op", OPS)
def test_a_caller_who_reads_every_row_is_answered_the_whole_counts(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a caller whose labels hide no row of the namespace is not answered what
    the hold keeps, the document other readers are not served counted."""
    _install(monkeypatch, None)
    _hide(corpus, "removal")
    got = _run(op)
    for hold in _holds(got):
        assert hold["counts_withheld"] is False
        # H-7 keeps sources a and b, a's hidden document among them; the dry runs of a
        # placement over a and of the removal of b keep a alone.
        assert hold["documents"] == (4 if op in ("place", "update") else 5)
        if op != "place":
            assert hold["deferred_deletions"] == {"retention": 2}
    if op == "get":
        assert HIDDEN in [d["source_uri"] for d in got["documents"]]


@pytest.mark.parametrize("op", ("update", "release"))
def test_a_change_whose_counts_are_withheld_needs_a_confirm_bound_to_its_targets(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a change whose counts are withheld goes through without a confirm, or
    when its hash binds anything but the hold and the targets it lets go."""
    _install(monkeypatch, "removal")
    got = _run(op)["would_run"]
    gone = ["source:b"] if op == "update" else ["source:a", "source:b", f"document:{HIDDEN}"]
    keys = [target_key(Target(*k.split(":", 1))) for k in gone]
    assert got["preview_sha256"] == would_run_sha256(
        "H-7",
        keys,
        groups=(),
        counts={},
        erasures=(),
        still_held=(),
        truncated=False,
        withheld=True,
    )
    body: dict[str, Any] = {"org": ORG, "namespace": NS, "hold_id": "H-7"}
    if op == "update":
        body["remove_targets"] = [HoldTargetInput(kind="source", value="b")]
    model = KnowledgeLegalHoldUpdateInput if op == "update" else KnowledgeLegalHoldReleaseInput
    handler = getattr(legal_holds, f"handle_knowledge_legal_hold_{op}")
    with pytest.raises(Exception, match="preview_sha256"):
        asyncio.run(handler(model(**body)))
    done = asyncio.run(
        handler(model(**body, confirm="H-7", preview_sha256=got["preview_sha256"]))
    ).model_dump()
    assert done["would_run"]["counts_withheld"] is True


@pytest.mark.parametrize("kind", [None, *sorted(SCOPES)])
@pytest.mark.parametrize("op", OPS)
def test_a_hold_op_holds_its_store_figures_back_before_its_first_statement(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str, kind: str | None
) -> None:
    """Fails when a hold op sends a statement before it holds the request's store figures
    back, in either world, for a caller who reads every row or one whose labels hide one:
    its counts read every row of the namespace, whatever the caller reads."""
    _install(monkeypatch, kind)
    monkeypatch.setattr(
        request_work, "withhold_store_parts", lambda: corpus.statements.append("held back")
    )
    _run(op)
    assert corpus.statements[0] == "held back"
    corpus.statements.clear()
    _hide(corpus, kind or "removal")
    _run(op)
    assert corpus.statements[0] == "held back"


class _Noted(list[tuple[str, bool]]):
    """`HoldsWorld.statements` with whether each statement ran as private work
    (`diagnostics.private_work`), which counts in none of the request's figures."""

    def append(self, name: Any) -> None:
        super().append((name, diagnostics.codes_only()))


def _noted(corpus: HoldsWorld, run: Callable[[], Any]) -> list[tuple[str, bool]]:
    """The statements `run` sends inside an HTTP request, the only place a block of work
    can be kept out of the request's figures (`ch.uncounted_in_request`), each with whether
    it ran as private work."""
    corpus.statements = _Noted()  # type: ignore[assignment]
    with request_work.http_owner({}):
        run()
    return list(corpus.statements)


@pytest.mark.parametrize("kind", sorted(SCOPES))
@pytest.mark.parametrize("op", OPS)
def test_a_caller_whose_counts_are_withheld_counts_only_as_private_work(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str, kind: str
) -> None:
    """Fails when a hold op counts what the hold keeps for a caller whose counts it
    withholds outside private work, or sends other statements with a document the caller
    is not served: the request's figures would then grow with that document. What such a
    caller's request counts is the audit row's record, counted whole as private work."""
    _install(monkeypatch, kind)
    without = _noted(corpus, lambda: _run(op))
    _hide(corpus, kind)
    assert _noted(corpus, lambda: _run(op)) == without
    counted = {name for name, private in without if not private}
    assert not COUNTING & counted, sorted(COUNTING & counted)


# The subject each hold op that changes a hold writes in its audit row, built by the
# transport from the op's input and answer.
_AUDITED: dict[str, Callable[[Any, Any], dict[str, Any]]] = {
    "place": legal_holds.place_audit_subject,
    "update": legal_holds.update_audit_subject,
    "release": legal_holds.release_audit_subject,
}
# What the dry runs of H-7 count over every document, in the world with each hidden row:
# the document under a removal is covered and its record let go; the shadow's waiting
# document is an erasure a removal or the release lets finish.
_WHOLE: dict[str, dict[str, dict[str, int]]] = {
    "removal": {
        "place": {"documents": 4},
        "update": {"documents": 0, "erasures": 0},
        "release": {"documents": 2, "erasures": 0},
    },
    "shadow": {
        "place": {"documents": 3},
        "update": {"documents": 0, "erasures": 1},
        "release": {"documents": 1, "erasures": 1},
    },
}


def _audited(op: str, **sent: Any) -> dict[str, Any]:
    """The audit subject `op` on H-7 writes (`_body`, with the fields of `sent`), built
    from its answer in the request that ran it, as the transport builds it."""
    body = _body(op).model_copy(update=sent)

    async def call() -> dict[str, Any]:
        handler = getattr(legal_holds, f"handle_knowledge_legal_hold_{op}")
        return _AUDITED[op](body, (await handler(body)).model_dump())

    return asyncio.run(call())


def _counts(subject: dict[str, Any]) -> dict[str, Any]:
    """The counts an audit subject records."""
    return {"documents": subject["documents"]} if "documents" in subject else subject["would_run"]


def _no_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request with no caller (auth off): its plain scope reads no set, and it has no
    reader to hide a row from."""

    async def plain(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=tuple(targets or ()))

    monkeypatch.setattr(label_scope, "_loader", plain)
    monkeypatch.setattr(auth_context, "current_auth", lambda: None)


@pytest.mark.parametrize("hidden", sorted(SCOPES))
@pytest.mark.parametrize("kind", [None, *sorted(SCOPES)])
def test_a_hold_op_records_its_counts_whole_whoever_sends_it(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, kind: str | None, hidden: str
) -> None:
    """Fails when a hold op's audit row, in an org that may hold a labelled row, records
    counts cut by its caller's labels, or none: the row is the compliance record of what a
    placement covered and what a change let run, so it counts every document it covers,
    the one its caller is not served included, as a request
    with no caller counts them, whoever sends the op. `audit.list` cuts the counts for
    each reader."""
    _install(monkeypatch, kind)
    _hide(corpus, hidden)
    recorded = {op: _counts(_audited(op)) for op in _AUDITED}
    assert recorded == _WHOLE[hidden]
    with monkeypatch.context() as m:
        _no_caller(m)
        assert {op: _counts(_audited(op)) for op in _AUDITED} == recorded


def _hide_repository(w: HoldsWorld, kind: str) -> None:
    """The second world of a repository target: the repository's one document in the
    namespace, which the caller is not served."""
    inside = address(RID, "README.md")
    if kind == "removal":
        w.doc(inside, title="README.md", reach_removed=[ENTRY])
    else:
        # The tombstone a labelled write left under the namespace when it moved the
        # document into the shadow under set 7, which the caller does not read.
        w.doc(inside, deleted=True)


def _repository_outcome(op: str, *, dry_run: bool = True) -> Any:
    """The answer of a call that places a hold over the repository, or adds it to H-7,
    dumped as the wire carries it, or the reason of its refusal. An applied update sends
    the confirm of its own dry run."""
    target = [HoldTargetInput(kind="repository", value=f"repo:{RID}")]
    body: Any = (
        _body("place").model_copy(update={"targets": target, "dry_run": dry_run})
        if op == "place"
        else KnowledgeLegalHoldUpdateInput(
            org=ORG, namespace=NS, hold_id="H-7", add_targets=target, dry_run=True
        )
    )
    handler = getattr(legal_holds, f"handle_knowledge_legal_hold_{op}")
    try:
        if op == "update" and not dry_run:
            preview = asyncio.run(handler(body)).would_run.preview_sha256
            body = body.model_copy(
                update={"dry_run": False, "confirm": "H-7", "preview_sha256": preview}
            )
        return asyncio.run(handler(body)).model_dump()
    except BadConfigError as e:
        return e.extra["reason"]


# The warning a caller whose counts are withheld is answered for RID.
UNREAD = (
    f"repo:{RID} is not a repository you read in the code index; the hold keeps whatever "
    "its addresses hold in this namespace, nothing if the id is mistyped."
)


def _registry(monkeypatch: pytest.MonkeyPatch, readable: Collection[str] | None) -> list[str]:
    """`code_readers.readable_repo` over a registry where the caller reads the repositories
    of the ids in `readable` and no other (an unknown one answers as an unreadable one);
    None: a registry this process has not read yet. Returns the references asked."""
    asked: list[str] = []

    async def readable_repo(org: str, ref: str) -> Repository | None:
        asked.append(ref)
        if readable is None:
            raise RegistryUnread("the self-service repository registry is not read yet; retry")
        rid = ref.removeprefix("repo:")
        return Repository(rid, "acme/handbook", "handbook") if rid in readable else None

    monkeypatch.setattr(legal_holds.code_readers, "readable_repo", readable_repo)
    return asked


@pytest.mark.parametrize("kind", sorted(SCOPES))
@pytest.mark.parametrize("op", ("place", "update"))
def test_a_repository_target_is_taken_alike_whether_or_not_it_has_a_document_the_caller_is_not_served(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str, kind: str
) -> None:
    """Fails when a placement or an added target over a repository answers a caller whose
    counts are withheld otherwise, or sends other statements, when the repository's only
    document in the namespace is one they are not served than when it has none there:
    refused in one world and held in the other. Such a caller has the repository accepted
    with no check of its documents, as their answer counts none of it, and is warned by
    the code index alone."""
    _install(monkeypatch, kind)
    _registry(monkeypatch, readable=set())
    answers: list[Any] = []
    without = _noted(corpus, lambda: answers.append(_repository_outcome(op)))
    _hide_repository(corpus, kind)
    hidden = _noted(corpus, lambda: answers.append(_repository_outcome(op)))
    assert answers[1] == answers[0]
    assert hidden == without
    hold = answers[0]["hold"]
    assert hold["counts_withheld"] is True
    assert ("repository", RID) in [(t["kind"], t["value"]) for t in hold["targets"]]
    assert answers[0]["warnings"] == [UNREAD]


@pytest.mark.parametrize("caller", ("whole", "none"))
@pytest.mark.parametrize("op", ("place", "update"))
def test_a_caller_whose_counts_are_whole_is_refused_a_repository_with_no_document(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str, caller: str
) -> None:
    """Fails when a caller who reads every row of the namespace and of its shadow, or a
    request with no caller, is not refused a repository with no document in the namespace
    (`unknown_repository`, the refusal a mistyped id gets), or is refused one whose only
    document other readers are not served, or is warned of it or checked against the code
    index: the refusal tells them a mistyped id."""
    _install(monkeypatch, None)
    if caller == "none":
        _no_caller(monkeypatch)
    asked = _registry(monkeypatch, readable=set())
    assert _repository_outcome(op) == "unknown_repository"
    _hide_repository(corpus, "removal")
    got = _repository_outcome(op)
    assert got["hold"]["counts_withheld"] is False
    assert {c["target"]: c["documents"] for c in got["hold"]["coverage"]}[f"repository:{RID}"] == 1
    assert got["warnings"] == [] and asked == []


@pytest.mark.parametrize("op", ("place", "update"))
def test_a_caller_whose_counts_are_withheld_is_warned_of_a_repository_they_do_not_read(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a caller whose counts are withheld is not warned of a repository target
    that is not one they read in the code index (an unknown id and an unreadable
    repository alike), is warned of one they read, or is refused or warned when the
    registry cannot be read, which is noted in `degraded` instead."""
    _install(monkeypatch, "removal")

    async def none_rolling(srcs: Any) -> frozenset[str]:
        return frozenset()

    # H-7's sources roll under no window, so the answer's warnings are the repository's.
    monkeypatch.setattr(revocation_purge, "rolling_ids", none_rolling)
    asked = _registry(monkeypatch, readable=set())
    assert _repository_outcome(op)["warnings"] == [UNREAD]
    assert asked == [f"repo:{RID}"]
    _registry(monkeypatch, readable={RID})
    assert _repository_outcome(op)["warnings"] == []
    _registry(monkeypatch, readable=None)
    with degradations.scoped() as notes:
        got = _repository_outcome(op)
    assert got["warnings"] == [] and got["hold"]["counts_withheld"] is True
    assert notes == [
        "knowledge: hold_warnings_unread (BACKEND_UNAVAILABLE: the self-service repository "
        "registry is not read yet; retry)"
    ]


@pytest.mark.parametrize("kind", sorted(SCOPES))
@pytest.mark.parametrize("op", ("place", "update"))
def test_an_applied_op_of_a_caller_whose_counts_are_withheld_stores_a_repository_with_no_document(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str, kind: str
) -> None:
    """Fails when an applied placement, or an applied update in both of its passes (the
    second under the hold's lease), by a caller whose counts are withheld refuses a
    repository with no document in the namespace, stores a hold that does not name it,
    reads the namespace's documents for it outside private work, or writes it before every
    server reads repository targets."""
    _install(monkeypatch, kind)
    _ready(monkeypatch)
    _registry(monkeypatch, readable=set())
    passes: list[tuple[bool, bool, list[Target]]] = []
    validated = legal_holds._validated

    async def recorded(*a: Any, **k: Any) -> tuple[Target, ...]:
        out = await validated(*a, **k)
        passes.append((k["write"], k.get("taken", False), [t for t in out if t.kind != "source"]))
        return out

    monkeypatch.setattr(legal_holds, "_validated", recorded)
    corpus.fleet_short = {HOLD_TARGETS_MIGRATION}
    with pytest.raises(OverloadedError) as e:
        _repository_outcome(op, dry_run=False)
    assert e.value.extra["reason"] == "rollout_incomplete"
    assert corpus.writes == []
    corpus.fleet_short = set()
    passes.clear()
    answers: list[Any] = []
    sent = _noted(corpus, lambda: answers.append(_repository_outcome(op, dry_run=False)))
    assert ("repository", RID, "") in corpus.writes[-1]["targets"]
    assert ("repository_counts", False) not in sent
    assert answers[0]["hold"]["counts_withheld"] is True and answers[0]["warnings"] == [UNREAD]
    repo = [Target("repository", RID)]
    applied = [(True, False, repo), (True, True, repo)] if op == "update" else [(True, False, repo)]
    assert passes[-len(applied) :] == applied


def _ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fleet ready for placements."""

    async def ready() -> bool:
        return True

    monkeypatch.setattr(legal_holds, "place_ready", ready)


def _applied(op: str) -> dict[str, Any]:
    """The fields that apply `op` on H-7, with the hash of the caller's own dry run."""
    if op == "place":
        return {"dry_run": False}
    preview = _run(op)["would_run"]["preview_sha256"]
    return {"dry_run": False, "confirm": "H-7", "preview_sha256": preview}


@pytest.mark.parametrize("hidden", sorted(SCOPES))
@pytest.mark.parametrize("kind", [None, *sorted(SCOPES)])
@pytest.mark.parametrize("op", sorted(_AUDITED))
def test_an_applied_hold_op_records_its_counts_whole(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str, kind: str | None, hidden: str
) -> None:
    """Fails when an applied placement, removal or release records counts cut by its
    caller's labels, or none: it records what its dry run counts over every document,
    counted under the op's lease."""
    _install(monkeypatch, kind)
    _ready(monkeypatch)
    _hide(corpus, hidden)
    subject = _audited(op, **_applied(op))
    assert subject["dry_run"] is False and corpus.writes
    assert _counts(subject) == _WHOLE[hidden][op]


class _CountFailed(Exception):
    pass


@pytest.mark.parametrize("kind", sorted(SCOPES))
def test_a_placement_whose_record_cannot_be_counted_writes_no_hold(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when a placement whose counts the answer withholds writes its hold before it
    counts what its audit row records, or writes it when that count fails: the count is
    taken under the lease before the write, so a failed count refuses the placement with
    nothing written, as a change that lets something run is refused."""
    _install(monkeypatch, kind)
    _ready(monkeypatch)
    real = legal_holds.coverage

    async def failing(org: str, ns: str, holds: Any, counted: Any, *a: Any, **k: Any) -> Any:
        if ns in counted.whole:  # the record's count, over every document
            assert corpus.leases_taken and not corpus.writes
            raise _CountFailed
        return await real(org, ns, holds, counted, *a, **k)

    monkeypatch.setattr(legal_holds, "coverage", failing)
    with pytest.raises(_CountFailed):
        _audited("place", dry_run=False)
    assert corpus.leases_taken and corpus.writes == []


@pytest.mark.parametrize("kind", sorted(SCOPES))
@pytest.mark.parametrize(
    ("op", "when"), [("update", "sent"), ("release", "sent"), ("release", "under the lease")]
)
def test_a_stale_confirm_is_refused_before_any_count_of_the_record(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, op: str, when: str, kind: str
) -> None:
    """Fails when a change whose counts the answer withholds counts what its audit row
    records before the confirm that binds it passes: a stale confirm, sent so or made
    stale by a change to the hold's targets once the lease is taken, is refused with no
    statement that counts, private work included, and nothing written."""
    _install(monkeypatch, kind)
    applied = _applied(op)
    if when == "sent":
        applied["preview_sha256"] = "0" * 64
    else:
        take = corpus.cluster_lease

        @contextlib.asynccontextmanager
        async def changed(name: str, **k: Any) -> AsyncIterator[None]:
            async with take(name, **k):
                corpus.seed(7, ("source", "a"), ("source", "b"), version=2)
                yield

        monkeypatch.setattr(leases, "cluster_lease", changed)

    def refused() -> None:
        with pytest.raises(PreconditionFailedError):
            _audited(op, **applied)

    sent = _noted(corpus, refused)
    assert not COUNTING & {name for name, _ in sent}, sent
    assert corpus.writes == []


PLACE = "knowledge.legal_hold.place"
HOLD_EVENTS = (PLACE, "knowledge.legal_hold.update", "knowledge.legal_hold.release")
_ONE_SOURCE = {"source": 1, "document": 0, "repository": 0}
_NONE = {"source": 0, "document": 0, "repository": 0}
# Each reader of a hold op's audit row, and whether it reads the counts over the
# namespace's documents and the erasures count.
READERS: dict[str, tuple[bool, bool]] = {
    "no caller": (True, True),
    "whole, no labelled row": (True, True),
    "whole": (True, False),
    "removal": (False, False),
    "shadow": (False, False),
}


def _stored(event: str, documents: int, erasures: int) -> dict[str, Any]:
    """A hold op's audit subject as stored, with its counts whole."""
    if event == PLACE:
        return {"hold_id": "H-7", "targets": _ONE_SOURCE, "documents": documents, "dry_run": False}
    run = {"documents": documents, "erasures": erasures}
    if event == "knowledge.legal_hold.update":
        return {
            "hold_id": "H-7",
            "added": _NONE,
            "removed": _ONE_SOURCE,
            "reason_changed": False,
            "would_run": run,
            "dry_run": False,
        }
    return {"hold_id": "H-7", "released": True, "would_run": run, "dry_run": False}


def _row(event: str, subject: dict[str, Any]) -> AuditRow:
    return AuditRow(
        ts=datetime(2000, 1, 1, 12, 0, 0),
        event_type=event,
        org=ORG,
        namespace=NS,
        actor=ADMIN,
        subject=json.dumps(subject, sort_keys=True),
        request_id="r-1",
        row_hash="a" * 64,
    )


def _names_none(monkeypatch: pytest.MonkeyPatch, module: Any) -> None:
    """No name a row holds is checked: a hold op's subject names none."""

    async def none_read(*_: Any, **__: Any) -> frozenset[str]:
        return frozenset()

    async def none_administered(*_: Any, **__: Any) -> set[str]:
        return set()

    monkeypatch.setattr(module, "readable_names", none_read)
    monkeypatch.setattr(module, "listed_namespaces", none_read)
    monkeypatch.setattr(module, "administered_namespaces", none_administered)


def _listed(monkeypatch: pytest.MonkeyPatch, row: AuditRow) -> tuple[dict[str, Any], str]:
    """`row` as `audit.list` answers it to the request's caller: its subject and hash."""
    _names_none(monkeypatch, audit_app)
    [out] = asyncio.run(audit_app._answered(ORG, [row], notes=False))
    return json.loads(out.subject), out.row_hash


def _exported(monkeypatch: pytest.MonkeyPatch, row: AuditRow) -> dict[str, Any]:
    """`row`'s subject as `erasure.export` answers it to the request's caller."""
    _names_none(monkeypatch, erasure_handlers)
    _, [out] = asyncio.run(erasure_handlers._as_answered(ORG, [], [row.model_dump()]))
    return json.loads(str(out["subject"]))


def _reader(monkeypatch: pytest.MonkeyPatch, reader: str) -> None:
    if reader == "no caller":
        _no_caller(monkeypatch)
        return
    _install(monkeypatch, None if reader.startswith("whole") else reader)
    if reader == "whole, no labelled row":

        async def unlabelled(org: str) -> bool:
            return False

        monkeypatch.setattr(label_scope, "_labels_possible", unlabelled)


def _uncounted(subject: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in subject.items() if k not in ("documents", "would_run")}


@pytest.mark.parametrize("reader", sorted(READERS))
@pytest.mark.parametrize("event", HOLD_EVENTS)
def test_a_hold_rows_counts_go_only_to_a_reader_whose_labels_hide_none_they_count(
    monkeypatch: pytest.MonkeyPatch, event: str, reader: str
) -> None:
    """Fails when `audit.list` or `erasure.export` serves a hold op's counts to a reader
    whose labels may hide a row they count, or withholds them from one whose labels hide
    none. The counts over the namespace's documents go to a reader whose label scope keeps
    every row of the namespace and of its shadow; the erasures count, which also counts the
    shadow's waiting documents, goes to such a reader only in an org that may hold no
    labelled row, since a label state cannot vouch for a set it has not loaded; a request
    with no caller reads every count. A withheld count reads null beside
    `counts_withheld`, never as part of a count, and the row answers no `row_hash`."""
    _reader(monkeypatch, reader)
    documents, erasures = READERS[reader]
    stored = _stored(event, 4, 1)
    served, row_hash = _listed(monkeypatch, _row(event, stored))
    assert _exported(monkeypatch, _row(event, stored)) == served
    counts = _counts(served)
    assert counts["documents"] == (4 if documents else None)
    if event != PLACE:
        assert counts["erasures"] == (1 if erasures else None)
    whole = documents and (erasures or event == PLACE)
    assert served.pop("counts_withheld", False) is not whole
    assert _uncounted(served) == _uncounted(stored)
    assert (row_hash == "a" * 64) is whole


@pytest.mark.parametrize("event", HOLD_EVENTS)
def test_a_label_state_that_cannot_be_read_serves_no_hold_count_and_marks_the_request(
    monkeypatch: pytest.MonkeyPatch, event: str
) -> None:
    """Fails when `audit.list` or `erasure.export` serves a hold op's counts, or the row's
    hash, to a caller whose label state could not be read, or answers as if it were
    whole: each count reads null beside `counts_withheld`, the row answers no `row_hash`,
    and the request is marked answered unverified."""
    _install(monkeypatch, None)

    async def unreadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise LabelStateUnavailable

    monkeypatch.setattr(label_scope, "_loader", unreadable)
    stored = _stored(event, 4, 1)
    listed, exported = request_work.RequestWork(), request_work.RequestWork()
    with request_work.bind(listed):
        served, row_hash = _listed(monkeypatch, _row(event, stored))
    with request_work.bind(exported):
        assert _exported(monkeypatch, _row(event, stored)) == served
    assert set(_counts(served).values()) == {None}
    assert served.pop("counts_withheld") is True
    assert _uncounted(served) == _uncounted(stored)
    assert row_hash == ""
    assert listed.answered_unverified and exported.answered_unverified


@pytest.mark.parametrize("stored", ["not json", "[4, 1]", '"H-7"'])
@pytest.mark.parametrize("event", HOLD_EVENTS)
def test_a_hold_row_whose_subject_is_no_object_is_withheld_whole(event: str, stored: str) -> None:
    """Fails when a hold op's row whose subject is no JSON object, which no builder writes,
    is served as stored to any reader: its counts cannot be told from the rest of it, so
    it is withheld whole."""
    every = AuditCounts(documents=True, erasures=True)
    for shown in (every, NO_COUNTS):
        served = caller_audit_subject(event, stored, org=ORG, hold_counts=shown)
        assert json.loads(served) == {"counts_withheld": True}


@pytest.mark.parametrize("run", ["4 records", [4, 1], 4, None])
@pytest.mark.parametrize("event", HOLD_EVENTS[1:])
def test_a_change_row_whose_would_run_is_no_object_is_withheld(event: str, run: Any) -> None:
    """Fails when a removal's or a release's row whose `would_run` is no JSON object, which
    no builder writes, is served as stored to any reader: its counts cannot be told apart,
    so it reads null beside `counts_withheld`, the rest of the subject as stored."""
    stored = {**_stored(event, 4, 1), "would_run": run}
    every = AuditCounts(documents=True, erasures=True)
    for shown in (every, NO_COUNTS):
        served = json.loads(
            caller_audit_subject(event, json.dumps(stored), org=ORG, hold_counts=shown)
        )
        assert served == {**stored, "would_run": None, "counts_withheld": True}


@pytest.mark.parametrize("kind", sorted(SCOPES))
@pytest.mark.parametrize("event", HOLD_EVENTS)
def test_a_hold_row_a_partial_reader_reads_is_the_same_with_and_without_a_hidden_row(
    monkeypatch: pytest.MonkeyPatch, event: str, kind: str
) -> None:
    """Fails when a hold op's audit row, read by a caller whose labels hide a document of
    the namespace, differs with that document: its counts, stored whole, move with it. The
    same holds of `erasure.export` and of a namespace snapshot's audit tail, which leaves
    the counts out for every reader, since the file leaves the server."""
    _install(monkeypatch, kind)
    without, hidden = _row(event, _stored(event, 3, 0)), _row(event, _stored(event, 4, 1))
    assert _listed(monkeypatch, without) == _listed(monkeypatch, hidden)
    assert _exported(monkeypatch, without) == _exported(monkeypatch, hidden)
    tails = [
        json.loads(caller_audit_subject(event, r.subject, org=ORG, withhold_items=True))
        for r in (without, hidden)
    ]
    assert tails[0] == tails[1]
    assert set(_counts(tails[0]).values()) == {None}
    assert tails[0]["counts_withheld"] is True


@pytest.mark.parametrize("kind", sorted(SCOPES))
def test_a_source_read_counts_the_held_documents_the_caller_is_served(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """Fails when a source read's hold fields differ with a held document the caller is
    not served: `documents_on_hold` counts the documents the caller is served, and
    `deferred_deletions`, which counts every record, is withheld."""
    _install(monkeypatch, kind)

    def read() -> list[dict[str, Any]]:
        entries = [SimpleNamespace(name="a"), SimpleNamespace(name="b")]
        asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
        return [vars(e) for e in entries]

    without = read()
    _hide(corpus, kind)
    assert read() == without
    assert without[0]["documents_on_hold"] == 3
    assert without[0]["deferred_deletions"] is None
    assert without[0]["hold_counts_withheld"] is True


def test_a_source_read_answers_a_whole_reader_every_count(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose labels hide no row of the namespace is not answered the
    deferred deletions, or is told its counts are withheld."""
    _install(monkeypatch, None)
    _hide(corpus, "removal")
    entries = [SimpleNamespace(name="a")]
    asyncio.run(legal_holds.fill_sources(ORG, NS, entries))
    assert vars(entries[0]) == {
        "name": "a",
        "on_hold": True,
        "hold_ids": ["H-7"],
        "documents_on_hold": 4,
        "deferred_deletions": {"retention": 2},
        "hold_counts_withheld": None,
    }


def test_a_page_answers_each_namespace_its_own_counts(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a list page over a namespace whose counts the caller is answered and one
    whose counts are withheld answers either as the other, counts the withheld one, or
    lets a document the caller is not served move the page's answer or statements."""
    corpus.source("a", ns=OTHER)
    corpus.doc("docs://o/0", "a", ns=OTHER, title="O 0")
    corpus.doc("docs://o/1", "a", ns=OTHER, title="O 1")
    corpus.seed(3, ("source", "a"), ns=OTHER)
    corpus.defer("docs://o/0", "a", "retention", ns=OTHER)
    _install(monkeypatch, "removal")  # a removal of NS alone: OTHER's rows are all read
    page = KnowledgeLegalHoldListInput(org=ORG, namespace=NS, namespaces=[NS, OTHER])
    given: dict[str, set[str]] = {}

    def noting(name: str, namespaces: Callable[[Any], set[str]]) -> None:
        read = getattr(store, name)

        async def call(org: str, arg: Any, *a: Any, **k: Any) -> Any:
            given.setdefault(name, set()).update(namespaces(arg))
            return await read(org, arg, *a, **k)

        monkeypatch.setattr(store, name, call)

    for name in ("page_source_combos", "page_repository_counts"):
        noting(name, lambda holds: {ns for ns, _ in holds})
    for name in (
        "document_rows",
        "deferred_counts",
        "deferred_on_document_targets",
        "waiting_erasure_counts",
    ):
        noting(name, set)

    def listed() -> tuple[dict[str, Any], list[str]]:
        corpus.statements.clear()
        got = asyncio.run(legal_holds.handle_knowledge_legal_hold_list(page)).model_dump()
        return {h["namespace"]: h for h in got["holds"]}, list(corpus.statements)

    without, sent = listed()
    _hide(corpus, "removal")
    assert listed() == (without, sent)
    assert without[NS]["counts_withheld"] is True and without[NS]["documents"] is None
    assert {c["documents"] for c in without[NS]["coverage"]} == {None}
    assert without[OTHER]["counts_withheld"] is False
    assert without[OTHER]["documents"] == 2
    assert without[OTHER]["deferred_deletions"] == {"retention": 1}
    assert without[OTHER]["coverage"][0]["documents"] == 2
    # Each count read the page sends is given the namespace whose counts it answers alone.
    assert {"page_source_combos", "document_rows", "deferred_counts"} <= set(given)
    assert {"waiting_erasure_counts"} <= set(given)
    assert {name: {OTHER} for name in given} == given


def test_a_shadow_document_of_a_set_the_scope_has_not_loaded_counts_for_no_reader(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a caller whose label state hides nothing is answered a waiting erasure
    of a shadow document whose label set the scope does not read, one this process has
    not loaded (newer than its copy) or no longer stores: the scope's state says nothing
    of such a set, so the rows are judged one by one. A set the scope reads counts."""
    _install(monkeypatch, None)  # reads set 7, the only set its copy loaded
    assert label_scope.keeps_every_row(asyncio.run(label_scope.scope(ORG, [NS])), NS)
    unloaded = ((NS, "e-9", "", "a", "", "", 1, 0), 9)
    for op in ("get", "release"):
        without = _run(op)
        corpus.waits.append(unloaded)  # type: ignore[attr-defined]
        assert _run(op) == without
        corpus.waits.remove(unloaded)  # type: ignore[attr-defined]
    _hide(corpus, "shadow")  # a document of set 7
    got = _run("release")
    assert [e["erasure_id"] for e in got["hold"]["waiting_erasures"]] == ["e-1"]
    assert [e["erasure_id"] for e in got["would_run"]["erasures"]] == ["e-1"]


def test_a_request_with_no_caller_counts_a_shadows_waiting_document(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a request with no caller (auth off), whose plain scope reads no shadow
    set, leaves a shadow document's waiting erasure out of a hold's counts: it has no
    reader to hide a row from, and a change that lets the erasure finish would apply
    without its confirm."""

    async def plain(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=tuple(targets or ()))

    monkeypatch.setattr(label_scope, "_loader", plain)
    monkeypatch.setattr(auth_context, "current_auth", lambda: None)
    _hide(corpus, "shadow")
    # Removing source b lets no deferred deletion run: only the shadow's erasure waits.
    got = _run("update")
    assert got["would_run"]["counts_withheld"] is False
    assert not got["would_run"]["deferred_deletions"]
    assert [e["erasure_id"] for e in got["hold"]["waiting_erasures"]] == ["e-1"]
    assert [e["erasure_id"] for e in got["would_run"]["erasures"]] == ["e-1"]
    change = KnowledgeLegalHoldUpdateInput(
        org=ORG,
        namespace=NS,
        hold_id="H-7",
        remove_targets=[HoldTargetInput(kind="source", value="b")],
    )
    with pytest.raises(ValidationError) as e:
        asyncio.run(legal_holds.handle_knowledge_legal_hold_update(change))
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    assert corpus.writes == []


@pytest.mark.parametrize(
    ("scope", "whole"),
    [
        (LabelScope(targets=(NS,)), True),
        (LabelScope(targets=(NS,), shadows={SHADOW: (7,)}, loaded={SHADOW: frozenset({7})}), True),
        (LabelScope(targets=(NS,), unheld={"other": (ENTRY,)}), True),
        (LabelScope(targets=(NS,), unheld={NS: (ENTRY,)}), False),
        (LabelScope(targets=(NS,), summary_unread=True), False),
        (LabelScope(targets=(NS,), shadows_unread=True), False),
        (LabelScope(targets=(NS,), loaded={SHADOW: frozenset({7})}), False),
        (LabelScope(targets=(NS,), shadows={SHADOW: (7,)}, capped=frozenset({SHADOW})), False),
        (
            LabelScope(
                targets=(NS,),
                shadows={SHADOW: (7,)},
                loaded={SHADOW: frozenset({7})},
                per_item={SHADOW: frozenset({7})},
            ),
            False,
        ),
        (
            LabelScope(
                targets=(NS,), loaded={SHADOW: frozenset({7})}, own_only={SHADOW: frozenset({7})}
            ),
            False,
        ),
        (LabelScope(targets=(NS,), shadows_only=frozenset({NS})), False),
    ],
)
def test_a_scope_keeps_every_row_only_where_its_label_state_hides_none(
    scope: LabelScope, whole: bool
) -> None:
    """Fails when `keeps_every_row` answers a scope that may leave out a row of the
    namespace or its shadow as one that keeps them all, or the reverse."""
    assert label_scope.keeps_every_row(scope, NS) is whole
