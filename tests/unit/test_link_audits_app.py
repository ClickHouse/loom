"""`knowledge.links.audit` and the extractors' serving state over fake stores: the samples
drawn and shown, a label, the serving index, the downgrade a links read binds, the
worklist's versions and the source list's audit fields.

A defect these fail on: a sample drawn twice or from an owner or end the caller may not
read, a span cut from text of another revision or counted from the body alone, a label
of a sample the caller may not read answered otherwise than a missing one, a sample or
label of a version the profile no longer runs, a serving index read per source, an index
that cannot be read serving extractor rows strong, a downgrade bound past what one
parameter holds, and a source list or worklist that names a version's audit wrongly."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.errors import (
    LoomServerError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.identity.domain import relations
from server.knowledge.api.models_link_audits import KnowledgeLinksAuditInput
from server.knowledge.api.models_sources import KnowledgeSourceEntry, SourceExtractor
from server.knowledge.app import item_links_read, item_links_write, link_audits, source_profile
from server.knowledge.app.item_links_read import EVERY_EXTRACTOR, Resolved, StrongOnly
from server.knowledge.domain.addresses import key
from server.knowledge.domain.source_profile import SourceProfile, StoredProfile
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_store
from server.knowledge.store import link_audits as store
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.link_audits import Position
from server.operations.base import Role
from server.settings import settings

ORG, NS = "acme", "eng"
SRC = KnowledgeSource(ORG, NS, "tickets", "linear", "11111111-2222-4333-8444-000000000001")
OTHER = KnowledgeSource(ORG, "ops", "board", "linear", "11111111-2222-4333-8444-000000000002")
TICKET: dict[str, Any] = {
    "id": "ticket_refs",
    "version": 2,
    "pattern": r"\b(?P<project>[A-Z]{2,5})-(?P<number>[0-9]{1,6})\b",
    "address": {"template": "https://tracker.example.com/{project}/{number}", "context": "none"},
    "output": [{"type": "link", "relation": "references"}],
}
PROFILE = StoredProfile(SourceProfile.model_validate({"extractors": [TICKET]}), version=3)
DEFAULTS = StoredProfile(
    SourceProfile.model_validate({"extractors": [{"default": "closing_references"}]}), version=1
)
ASSERTER = "extractor:tickets/ticket_refs@2"
A = "https://tracker.example.com/OPS/1"
B = "https://tracker.example.com/OPS/2"
C = "https://tracker.example.com/OPS/3"
TARGET = "https://tracker.example.com/OPS/7"
AT = datetime(2026, 12, 1, 9, 0)


def _doc(uri: str, title: str, content: str, revision: int = 4) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id=f"d:{uri}",
        title=title,
        content=content,
        tags=["source:tickets"],
        version=1,
        ingested_at=AT,
        revision=revision,
    )


def _link(
    owner: str,
    to: str = TARGET,
    sample_id: str = "",
    *,
    relation: str = "references",
    swapped: bool = False,
) -> dict[str, Any]:
    """A live link `owner` holds to `to`, as `item_links` stores it: `swapped` for an
    inverse spelling, which stores the ends the other way."""
    ends = (to, owner) if swapped else (owner, to)
    return {
        "owner_uri": owner,
        "relation": relation,
        "from_address": ends[0],
        "to_address": ends[1],
        "to_key": key(ORG, ends[1]),
        "from_key": key(ORG, ends[0]),
        "sample_id": sample_id or f"{abs(hash((owner, to))):016x}"[:16],
    }


def _key(link: Mapping[str, Any]) -> tuple[str, str, int, int]:
    return (link["owner_uri"], link["relation"], link["to_key"], link["from_key"])


class World:
    """The stores the audit reads and writes, by what a test sets."""

    def __init__(self) -> None:
        self.profile = PROFILE
        self.gate = True
        self.docs: dict[str, DocumentRow] = {}
        # owners the caller may not read
        self.hidden: set[str] = set()
        # the live links of the version, read in key order past each arm's position
        self.candidates: list[dict[str, Any]] = []
        # sample ids of links a later version retracted
        self.retracted: set[str] = set()
        self.candidate_calls: list[dict[str, Any]] = []
        self.scopes = 0
        self.text_reads = 0
        self.rows: dict[str, dict[str, Any]] = {}
        self.inserted: list[dict[str, Any]] = []
        self.noted: list[tuple[str, str, int]] = []
        self.starts = [A, B, C]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        w = self

        async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
            return SRC if (namespace, name) == (NS, "tickets") else None

        async def links_open() -> bool:
            return w.gate

        async def read(src: KnowledgeSource) -> StoredProfile:
            return w.profile

        async def known_numbers(*_: Any) -> dict[str, int]:
            return {}

        async def sample_source_uris(org: str, ns: str, tag: str, n: int) -> list[str]:
            return list(w.starts)

        async def candidates(
            org: str,
            ns: str,
            asserter: str,
            arms: Sequence[Position],
            drawn: Sequence[str],
            *,
            per: int,
        ) -> list[dict[str, Any]]:
            w.candidate_calls.append(
                {"asserter": asserter, "arms": list(arms), "drawn": list(drawn)}
            )
            links = sorted(w.candidates, key=_key)
            return [
                {**c, "arm": i}
                for i, at in enumerate(arms)
                for c in [
                    c
                    for c in links
                    if c["owner_uri"] >= at.owner_uri
                    and _key(c) > tuple(at)
                    and c["sample_id"] not in drawn
                ][:per]
            ]

        async def live_samples(org: str, ns: str, asserter: str, owners: Sequence[str]) -> set[str]:
            return {
                c["sample_id"]
                for c in w.candidates
                if c["owner_uri"] in owners and c["sample_id"] not in w.retracted
            }

        async def load_relations(org: str, namespace: str) -> relations.RelationIndex:
            return relations.index(())

        async def samples(*audit: Any) -> list[dict[str, Any]]:
            return sorted((dict(r) for r in w.rows.values()), key=lambda r: r["sample_id"])

        async def sample(*audit: Any) -> dict[str, Any] | None:
            *_, sample_id = audit
            return dict(w.rows[sample_id]) if sample_id in w.rows else None

        async def insert_samples(rows: list[dict[str, Any]]) -> None:
            w.inserted += rows
            for r in rows:
                w.rows[r["sample_id"]] = r

        async def insert_label(row: dict[str, Any]) -> None:
            w.inserted.append(row)
            w.rows[row["sample_id"]] = row

        async def label_counts(*audit: Any) -> tuple[int, int, int]:
            labels = [r["label"] for r in w.rows.values()]
            return labels.count("correct"), labels.count("incorrect"), labels.count("unlabelled")

        async def scope_for(org: str, namespace: str) -> Any:
            w.scopes += 1
            return SimpleNamespace(org=org)

        async def head_columns(
            org: str, ns: str, uris: list[str], cols: Any, *, deleted: bool
        ) -> dict:
            return {
                u: {
                    "title": w.docs[u].title,
                    "tags": w.docs[u].tags,
                    "revision": w.docs[u].revision,
                }
                for u in uris
                if u in w.docs
            }

        async def visible(
            org: str, scope: Any, owners: Any, ends: Any = ()
        ) -> set[tuple[str, str]]:
            return {(NS, u) for u in w.docs if u not in w.hidden}

        async def resolve(scope: Any, ends: Mapping[int, Any]) -> dict[int, Resolved]:
            return {
                k: Resolved(e.address, NS, NS, e.address, "live", title=e.address)
                for k, e in ends.items()
                if e.address not in w.hidden
            }

        async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[DocumentRow]:
            w.text_reads += 1
            return [w.docs[u] for u in uris if u in w.docs]

        monkeypatch.setattr(sources_store, "get_source", get_source)
        monkeypatch.setattr(sources_store, "sample_source_uris", sample_source_uris)
        monkeypatch.setattr(item_links_write, "links_open", links_open)
        monkeypatch.setattr(source_profile, "read", read)
        monkeypatch.setattr(source_profile, "known_numbers", known_numbers)
        monkeypatch.setattr(link_audits, "load_relations", load_relations)
        for name, fn in (
            ("candidates", candidates),
            ("live_samples", live_samples),
            ("samples", samples),
            ("sample", sample),
            ("insert_samples", insert_samples),
            ("insert_label", insert_label),
            ("label_counts", label_counts),
        ):
            monkeypatch.setattr(store, name, fn)
        monkeypatch.setattr(item_links_read, "scope_for", scope_for)
        monkeypatch.setattr(item_links_read, "visible", visible)
        monkeypatch.setattr(item_links_read, "resolve", resolve)
        monkeypatch.setattr(documents_store, "head_columns", head_columns)
        monkeypatch.setattr(documents_store, "get_many_by_uris", get_many_by_uris)
        monkeypatch.setattr(
            link_audits,
            "note_document",
            lambda ns, uri, *, revision: w.noted.append((ns, uri, revision)),
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    link_audits._serving.clear()
    link_audits._starts.clear()
    link_audits._arms.clear()
    w = World()
    w.install(monkeypatch)
    token = current_auth_var.set(
        AuthInfo(
            subject="ops@acme.com",
            org=ORG,
            namespaces=(NS,),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    try:
        yield w
    finally:
        current_auth_var.reset(token)


def _input(**kw: Any) -> KnowledgeLinksAuditInput:
    return KnowledgeLinksAuditInput.model_validate(
        {"org": ORG, "namespace": NS, "source": "tickets", "extractor": "ticket_refs", **kw}
    )


# --- the op's arguments -------------------------------------------------------------------


@pytest.mark.parametrize(
    "kw",
    [
        {"action": "label"},
        {"action": "label", "sample_id": "0" * 16},
        {"action": "sample", "label": "correct"},
        {"action": "status", "sample_id": "0" * 16},
    ],
)
async def test_label_fields_belong_to_label(world: World, kw: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as e:
        await link_audits.handle_knowledge_links_audit(_input(**kw))
    assert e.value.to_detail()["reason"] == "audit_args"


async def test_an_unknown_source_or_extractor_is_not_found(world: World) -> None:
    with pytest.raises(NotFoundError, match="no source of that name"):
        await link_audits.handle_knowledge_links_audit(_input(source="board"))
    with pytest.raises(NotFoundError, match="no extractor of that id and version"):
        await link_audits.handle_knowledge_links_audit(_input(extractor="other_refs"))
    with pytest.raises(NotFoundError, match="no extractor of that id and version"):
        await link_audits.handle_knowledge_links_audit(_input(version=3))


async def test_only_the_current_version_is_sampled_or_labelled(world: World) -> None:
    for kw in (
        {"action": "sample"},
        {"action": "label", "sample_id": "0" * 16, "label": "correct"},
    ):
        with pytest.raises(PreconditionFailedError) as e:
            await link_audits.handle_knowledge_links_audit(_input(version=1, **kw))
        assert (e.value.status_code, e.value.to_detail()["reason"]) == (
            409,
            "extractor_version_not_current",
        )
    earlier = await link_audits.handle_knowledge_links_audit(_input(version=1))
    # An earlier version's rows read as leads, whatever its labels, and no label it could
    # be given would promote it.
    assert (earlier.version, earlier.serving, earlier.origin) == (1, "lead", "deployment")
    assert earlier.labels_to_pass is None


async def test_status_answers_before_the_gate_and_sample_waits(world: World) -> None:
    world.gate = False
    status = await link_audits.handle_knowledge_links_audit(_input())
    assert (status.version, status.labels, status.labels_to_pass, status.lower_bound) == (
        2,
        0,
        73,
        None,
    )
    assert (status.serving, status.verdict, status.floor) == ("lead", "undecided", 0.95)
    with pytest.raises(LoomServerError) as e:
        await link_audits.handle_knowledge_links_audit(_input(action="sample"))
    assert (e.value.status_code, e.value.to_detail()["reason"]) == (503, "rollout_incomplete")
    assert world.candidate_calls == []


# --- drawing and showing samples ----------------------------------------------------------


def _stored(link: Mapping[str, Any], revision: int, span: tuple[int, int]) -> dict[str, Any]:
    """`link` as a sample drawn at the owner's `revision`, unlabelled."""
    return store.sample_row(
        org=ORG,
        namespace=NS,
        source="tickets",
        extractor="ticket_refs",
        version=2,
        owner_namespace=NS,
        owner_revision=revision,
        link=link,
        span=span,
        actor="sys",
    )


async def test_sample_skips_drawn_and_invisible(world: World) -> None:
    world.docs = {
        A: _doc(A, "Login fails", "Blocked by OPS-7 since Monday."),
        B: _doc(B, "Hidden", "See OPS-7."),
        C: _doc(C, "Old", "See OPS-7."),
        TARGET: _doc(TARGET, "Root cause", "x"),
    }
    world.hidden = {B}
    drawn = _link(C, sample_id="00000000000000aa")
    world.rows[drawn["sample_id"]] = _stored(
        drawn, 4, (len("Old\n\nSee "), len("Old\n\nSee OPS-7"))
    )
    world.rows[drawn["sample_id"]]["label"] = "correct"
    world.candidates = [
        _link(A, sample_id="00000000000000a1"),
        _link(B, sample_id="00000000000000b1"),
        drawn,
    ]
    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=2))

    # Two arms, then the next start's in place of the two that read to the end; a link
    # drawn already, or examined in the round before, is not read again.
    assert world.candidate_calls == [
        {"asserter": ASSERTER, "arms": [Position(A), Position(B)], "drawn": ["00000000000000aa"]},
        {
            "asserter": ASSERTER,
            "arms": [Position(C)],
            "drawn": ["00000000000000a1", "00000000000000aa", "00000000000000b1"],
        },
    ]
    [shown] = answer.samples
    assert (shown.sample_id, shown.owner.address, shown.owner.title) == (
        "00000000000000a1",
        A,
        "Login fails",
    )
    assert shown.span is not None and shown.span.text == "OPS-7" and not shown.stale
    # The span counts the title, the blank line and the body as one text.
    whole = "Login fails\n\nBlocked by OPS-7 since Monday."
    assert whole[shown.span.start : shown.span.end] == "OPS-7"
    assert (shown.span.before, shown.span.after) == ("Login fails\n\nBlocked by ", " since Monday.")
    assert (shown.from_.address, shown.to.address, shown.to.state) == (A, TARGET, "live")
    assert shown.model_dump(by_alias=True)["from"]["address"] == A
    [row] = [r for r in world.inserted if r["sample_id"] == "00000000000000a1"]
    assert (row["label"], row["version"], row["owner_revision"], row["user_id"]) == (
        "unlabelled",
        store.SAMPLE_VERSION,
        4,
        "-",
    )
    assert world.noted == [(NS, A, 4)]
    assert (answer.correct, answer.unlabelled) == (1, 1)
    # One scope for the call, and each round's owners' text read once.
    assert (world.scopes, world.text_reads) == (1, 1)


async def test_a_draw_reads_on_past_the_links_it_left_out(world: World) -> None:
    """Every arm's first links are of owners the caller cannot read. A draw reads on past
    them round after round, and the next call reads on from where the last one stopped,
    to the readable links behind them."""
    owners = [f"https://tracker.example.com/OPS/{100 + i}" for i in range(24)]
    world.docs = {u: _doc(u, f"Ticket {u[-3:]}", "Blocked by OPS-7.") for u in owners}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    world.hidden = set(owners[:20])
    world.candidates = [_link(u, sample_id=f"{i:016x}") for i, u in enumerate(owners)]
    world.starts = [owners[0]]
    per_call = link_audits.DRAW_ROUNDS * link_audits.PER_START

    first = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    examined = len(world.candidate_calls)
    second = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert first.samples == [] and examined == link_audits.DRAW_ROUNDS
    # The second call's arm starts past the last link the first examined.
    assert world.candidate_calls[examined]["arms"] == [
        Position(*_key(world.candidates[per_call - 1]))
    ]
    [shown] = second.samples
    assert shown.owner.address == owners[20] and shown.span is not None


async def test_an_arm_past_the_last_link_is_not_read_again(world: World) -> None:
    world.docs = {TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    world.hidden = {A}
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=3))
    calls = len(world.candidate_calls)
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=3))
    # Each start's arm read to the end of the links: the hour's next call reads none.
    assert calls == 1 and len(world.candidate_calls) == calls


async def test_a_link_retracted_since_is_not_drawn(world: World) -> None:
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    world.retracted = {"00000000000000a1"}
    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert answer.samples == [] and world.inserted == []


@pytest.mark.parametrize(
    ("relation", "stored", "swapped"),
    [
        # an inverse spelling: stored under its relation, the ends swapped
        ("blocked_by", "blocks", True),
        # an alias: stored under the relation it names
        ("related_to", "references", False),
    ],
)
async def test_a_link_is_matched_in_the_form_it_is_stored(
    world: World, relation: str, stored: str, swapped: bool
) -> None:
    rule = {**TICKET, "output": [{"type": "link", "relation": relation}]}
    world.profile = StoredProfile(SourceProfile.model_validate({"extractors": [rule]}), version=3)
    world.docs = {A: _doc(A, "Login fails", "Waits on OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    link = _link(A, sample_id="00000000000000a1", relation=stored, swapped=swapped)
    world.candidates = [link]

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    [shown] = answer.samples
    assert (shown.relation, shown.from_.address, shown.to.address) == (
        stored,
        link["from_address"],
        link["to_address"],
    )
    assert shown.span is not None and shown.span.text == "OPS-7"


async def test_a_link_whose_match_is_gone_is_not_drawn(world: World) -> None:
    # The owner was edited and not derived again: its text no longer asserts the link.
    world.docs = {A: _doc(A, "Login fails", "Fixed now."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert answer.samples == [] and world.inserted == []


async def test_a_revised_owner_is_cut_again_or_shown_last_with_no_text(world: World) -> None:
    world.docs = {
        A: _doc(A, "Login fails", "Blocked by OPS-7."),
        B: _doc(B, "Slow page", "See OPS-7."),
        C: _doc(C, "Crash", "Also OPS-7."),
        TARGET: _doc(TARGET, "Root", "x"),
    }
    world.candidates = [_link(u, sample_id=f"00000000000000{n}") for n, u in (("a1", A), ("b1", B))]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=2))
    # A still asserts the link at its new revision, B no longer does; C was added since.
    world.docs[A] = _doc(A, "Login fails", "Rewritten. Still waits on OPS-7.", revision=5)
    world.docs[B] = _doc(B, "Slow page", "Rewritten: nothing about it here.", revision=5)
    world.candidates.append(_link(C, sample_id="00000000000000c1"))
    world.noted.clear()

    again = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=2))

    # A is cut again from its text now; B's stale sample does not fill the count, so C is
    # drawn beside it, and B is answered after them only when room is left.
    cut, drawn = again.samples
    assert (cut.sample_id, cut.owner_revision, cut.stale, cut.owner.state) == (
        "00000000000000a1",
        5,
        False,
        "live",
    )
    assert cut.span is not None and cut.span.text == "OPS-7"
    assert world.rows["00000000000000a1"]["owner_revision"] == 5
    assert world.rows["00000000000000a1"]["version"] == store.SAMPLE_VERSION + 1
    assert drawn.sample_id == "00000000000000c1"
    assert {n[1] for n in world.noted} == {A, C}
    roomy = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=5))
    stale = roomy.samples[-1]
    assert (stale.sample_id, stale.span, stale.stale, stale.owner.state, stale.owner_revision) == (
        "00000000000000b1",
        None,
        True,
        "revised",
        4,
    )


# --- labels -------------------------------------------------------------------------------


async def test_a_label_writes_a_later_version_with_the_caller(world: World) -> None:
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    link_audits._serving.put(ORG, link_audits.ServingIndex((), frozenset()))

    answer = await link_audits.handle_knowledge_links_audit(
        _input(action="label", sample_id="00000000000000a1", label="correct")
    )

    labelled = world.rows["00000000000000a1"]
    assert (labelled["label"], labelled["user_id"], labelled["session_id"]) == (
        "correct",
        "ops@acme.com",
        "-",
    )
    assert labelled["version"] > store.SAMPLE_VERSION
    assert (answer.correct, answer.labels, answer.labels_to_pass) == (1, 1, 72)
    assert answer.samples == []
    # The labelling replica reads the serving state again at the next links read.
    assert link_audits._serving.get(ORG) is None


async def test_label_of_an_unreadable_sample_is_not_found(world: World) -> None:
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    world.hidden = {A}
    label = {"action": "label", "label": "incorrect"}

    with pytest.raises(NotFoundError) as theirs:
        await link_audits.handle_knowledge_links_audit(
            _input(sample_id="00000000000000a1", **label)
        )
    with pytest.raises(NotFoundError) as absent:
        await link_audits.handle_knowledge_links_audit(
            _input(sample_id="0123456789abcdef", **label)
        )

    assert str(theirs.value) == str(absent.value) == "no such audit sample"
    assert world.rows["00000000000000a1"]["label"] == "unlabelled"


# --- the serving index --------------------------------------------------------------------


class IndexReads:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, labels: list[dict[str, Any]]) -> None:
        self.calls: list[str] = []
        self.fail = False
        reads = self

        async def active_sources_of(org: str) -> list[KnowledgeSource]:
            reads.calls.append("sources")
            return [SRC, OTHER]

        async def read_org(
            org: str, sources: Sequence[KnowledgeSource]
        ) -> dict[str, StoredProfile]:
            reads.calls.append("profiles")
            return {SRC.source_id: PROFILE, OTHER.source_id: DEFAULTS}

        async def org_label_counts(org: str) -> list[dict[str, Any]]:
            reads.calls.append("labels")
            if reads.fail:
                raise RuntimeError("store down")
            return labels

        monkeypatch.setattr(sources_store, "active_sources_of", active_sources_of)
        monkeypatch.setattr(source_profile, "read_org", read_org)
        monkeypatch.setattr(store, "org_label_counts", org_label_counts)


def _counts(
    ns: str, source: str, ext: str, version: int, correct: int, incorrect: int
) -> dict[str, Any]:
    return {
        "namespace": ns,
        "source_name": source,
        "extractor_id": ext,
        "extractor_version": version,
        "correct": correct,
        "incorrect": incorrect,
    }


@pytest.fixture
def fresh() -> Iterator[None]:
    link_audits._serving.clear()
    link_audits._failed.clear()
    yield
    link_audits._serving.clear()
    link_audits._failed.clear()


async def test_serving_index_costs_three_statements(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    reads = IndexReads(monkeypatch, [_counts(NS, "tickets", "ticket_refs", 2, 73, 0)])

    index = await link_audits.serving_index(ORG)
    again = await link_audits.serving_index(ORG)

    assert reads.calls == ["sources", "profiles", "labels"] and again is index
    assert index is not None
    by_ref = {a.ref: a.serving.serving for a in index.versions}
    assert by_ref == {"tickets/ticket_refs@2": "strong", "board/closing_references@1": "strong"}
    assert index.strong == {
        (NS, ASSERTER),
        ("ops", "extractor:board/closing_references@1"),
    }


async def test_callers_that_miss_the_index_at_once_share_one_read(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    reads = IndexReads(monkeypatch, [])
    first, second = await asyncio.gather(
        link_audits.serving_index(ORG), link_audits.serving_index(ORG)
    )
    assert first is second and reads.calls == ["sources", "profiles", "labels"]


async def test_serving_index_unreadable_fails_closed(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    reads = IndexReads(monkeypatch, [])
    reads.fail = True
    assert await link_audits.serving_index(ORG) is None
    assert await link_audits.downgrade_for(ORG, [NS]) is EVERY_EXTRACTOR


async def test_downgrade_binds_the_strong_pairs_in_reach_up_to_the_bound(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    IndexReads(monkeypatch, [_counts(NS, "tickets", "ticket_refs", 2, 73, 0)])
    assert await link_audits.downgrade_for(ORG, [NS]) == StrongOnly(frozenset({(NS, ASSERTER)}))
    # A fresh inline extractor serves leads: no pair of its namespace is bound.
    link_audits._serving.clear()
    IndexReads(monkeypatch, [])
    assert await link_audits.downgrade_for(ORG, [NS]) == StrongOnly(frozenset())
    many = frozenset(
        (NS, f"extractor:s{i}/x@1") for i in range(link_audits.DOWNGRADED_PAIRS_MAX + 1)
    )
    link_audits._serving.put(ORG, link_audits.ServingIndex((), many))
    assert await link_audits.downgrade_for(ORG, [NS]) is EVERY_EXTRACTOR
    assert await link_audits.downgrade_for(ORG, ["ops"]) == StrongOnly(frozenset())


async def test_a_below_floor_default_is_due_and_counted(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    IndexReads(monkeypatch, [_counts("ops", "board", "closing_references", 1, 51, 9)])
    due = {d.audited.ref: (d.state, d.label) for d in await link_audits.due_versions(ORG, "ops")}
    assert due == {
        "board/closing_references@1": (
            "below_floor",
            "board: closing_references v1: 277 more correct labels to promote",
        )
    }
    [fresh_inline] = await link_audits.due_versions(ORG, NS)
    assert (fresh_inline.state, fresh_inline.label) == (
        "too_few_labels",
        "tickets: ticket_refs v2: 73 more correct labels to promote",
    )

    async def labelled_orgs() -> list[str]:
        return [ORG]

    monkeypatch.setattr(store, "labelled_orgs", labelled_orgs)
    assert await link_audits.below_floor_count(stop_at=time.monotonic() + 60) == 1
    # A count the deadline cuts short is no count, not a part of one.
    assert await link_audits.below_floor_count(stop_at=time.monotonic()) is None


async def test_source_list_fills_each_extractor_audit(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    IndexReads(monkeypatch, [_counts(NS, "tickets", "ticket_refs", 2, 50, 0)])
    entry = KnowledgeSourceEntry.model_construct(
        name="tickets",
        extractors=[
            SourceExtractor(id="ticket_refs", version=2, origin="deployment", matched=3, linked=3),
            SourceExtractor(id="ticket_refs", version=1, origin="deployment", matched=0, linked=0),
        ],
    )
    monkeypatch.setattr(settings, "knowledge_extractor_precision_floor", 0.95)

    await link_audits.fill_serving(ORG, NS, [entry])

    current, earlier = entry.extractors
    assert (current.serving, current.labels, current.labels_to_pass) == ("lead", 50, 23)
    assert current.lower_bound == pytest.approx(0.92865, abs=1e-5)
    assert (earlier.serving, earlier.labels) == (None, None)
