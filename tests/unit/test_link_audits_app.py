"""`knowledge.links.audit` and the extractors' serving state over fake stores: the samples
drawn and shown, a label, the serving index, the downgrade a links read binds, the
worklist's versions and the source list's audit fields.

A defect these fail on: a sample drawn twice or from an owner or end the caller may not
read, an owner checked on a head without the namespace and label columns a links read's
check reads, a span cut from text of another revision or counted from the body alone, a
read receipt for an owner the answer does not show, a mirrored sample answered without
retaining the proof of the copies it rests on, a mirrored sample read, drawn past or
labelled under a per-item scope that serves no copy, a label of a sample the caller may
not read answered otherwise than a missing one, an answer's counts that take a sample
the caller may not read or one whose check could not verify, or that stop short of the
version's last page, an interval or labels to promote that move with such a sample, or a
serving state and verdict that leave its label out, labels to promote answered where the
caller's own labels would serve the version's links strong, a label of a sample whose text
changed, a sample or label of a version the profile no longer runs, a label written as its
version stops running left counting, a mirrored source left out of its audit, waiting
samples read past those a call answers, a sample whose owner or match is gone read again
by every call, a link of a retired sample that a later draw cannot take again, a draw that
keeps two samples of one arm in a round while as many starts as samples wanted have links
left, leaves the samples past an even share to a later round, or opens the same starts
first in every call, draw positions kept past the hour from the first draw or moved by a
draw whose samples were not stored, a serving index read per source or with no source to
list, a due index read on a links read's path or answering past its life, an index read
counted in the request of the first caller to miss it, an audit's figures that move with a
hidden label of its own namespace when its call misses the index, an index read begun
before a label answering the read after it, an index that cannot be read serving extractor
rows strong or saying nothing of it, a downgrade bound past what one parameter holds as it
is rendered, a floor count a deadline leaves short of some org at every pass, a source
list or worklist that names a version's audit wrongly or answers anything a hidden label
moves but its serving state and verdict, and a mirrored sample call run again that draws
or stores a sample a second time."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal

import pytest

from server.auth import authz, fail_closed, field_access, reach
from server.auth.context import current_auth, org_quota_key
from server.core import ch_params, label_scope, per_item_scope, request_work, tenant_pool
from server.core.ch import quota_key_var, sequential_reads_active, set_quota_key
from server.core.errors import (
    AuthInsufficientError,
    LoomServerError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.field_classes import MASKED, Declaration
from server.core.label_scope import ItemRef, LabelScope
from server.core.naming import is_reserved_name
from server.core.principals import process_caller
from server.identity.domain import relations
from server.knowledge.api.models_link_audits import KnowledgeLinksAuditInput, LinkAuditEnd
from server.knowledge.api.models_sources import KnowledgeSourceEntry, SourceExtractor
from server.knowledge.app import (
    copy_freshness,
    field_masking,
    item_links_read,
    item_links_write,
    link_audits,
    link_targets,
    mirrors,
    source_profile,
    source_publication,
)
from server.knowledge.app import worklist as knowledge_worklist
from server.knowledge.app.item_links_read import (
    EVERY_EXTRACTOR,
    LinkScope,
    Resolved,
    ServedRow,
    StrongOnly,
)
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain import hidden_text, reference_rules
from server.knowledge.domain.addresses import decision_address, key
from server.knowledge.domain.link_audits import Verdict, serving_of
from server.knowledge.domain.source_profile import SourceProfile, StoredProfile, extractor_specs
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    KnowledgeSource,
    mirror_uri,
    source_id_tag,
)
from server.knowledge.store import documents as documents_store
from server.knowledge.store import link_audits as store
from server.knowledge.store import mirrors as mirrors_store
from server.knowledge.store import source_rules
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.link_audits import Position
from server.memory.app.decision_ends import DecisionEnd
from server.observability import degradations
from server.observability.event_args import request_work_columns
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import gates
from server.transport.http import server_timing_header
from tests.unit._field_class_world import parties_world, requests_with_another_party
from tests.unit.ch_fake import RecordingCH
from tests.unit.clock_fake import ManualClock
from tests.unit.principals import acting_as, over_http, principal

ORG, NS = "acme", "eng"
SRC = KnowledgeSource(ORG, NS, "tickets", "linear", "11111111-2222-4333-8444-000000000001")
OTHER = KnowledgeSource(ORG, "ops", "board", "linear", "11111111-2222-4333-8444-000000000002")
# A source of the same name whose copies live in its namespace's mirror, keyed by its id.
MIRRORED = KnowledgeSource(
    ORG, NS, "tickets", "linear", "11111111-2222-4333-8444-000000000003", access=MIRRORED_ACCESS
)
MIRROR = "acl-00112233445566778899aabb"
MIRRORED_ASSERTER = f"extractor:{MIRRORED.source_id}/ticket_refs@2"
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
# A namespace admin who is a person, and an agent's service token with the same role.
PERSON = principal(
    Role.ADMIN, org=ORG, namespaces=(NS,), subject="ops@acme.com", service_account=False
)
AGENT = principal(Role.ADMIN, org=ORG, namespaces=(NS,))
# Another mirrored source of the namespace, whose copies share the mirror.
OTHER_MIRRORED_ID = "11111111-2222-4333-8444-000000000004"


def _doc(
    uri: str, title: str, content: str, revision: int = 4, tags: Sequence[str] = ("source:tickets",)
) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id=f"d:{uri}",
        title=title,
        content=content,
        tags=list(tags),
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
        self.source = SRC
        # where the source's items and links live, and its namespace's live mirror
        self.owner_ns = NS
        self.mirror = ""
        # the mirrored sources whose copies the caller's read plan binds in the mirror
        self.bound = {MIRRORED.source_id}
        self.profile = PROFILE
        self.gate = True
        self.fail_insert = False
        self.docs: dict[str, DocumentRow] = {}
        # owners the caller may not read: out of its reach, or copies the plan refuses
        self.hidden: set[str] = set()
        # copies the plan admits that search and listing do not show the caller
        self.unlisted: set[str] = set()
        # the caller's label scope, and the removals each owner's head carries
        self.labels = LabelScope(targets=(NS,))
        self.removed: dict[str, tuple[str, ...]] = {}
        # the copies each end rests on, by its address
        self.end_copies: dict[str, tuple[Admitted, ...]] = {}
        # each proof an answer retained, as (plan, admissions)
        self.retained: list[tuple[Any, tuple[Admitted, ...]]] = []
        # the live links of the version, read in key order past each arm's position
        self.candidates: list[dict[str, Any]] = []
        # sample ids of links a later version retracted
        self.retracted: set[str] = set()
        self.candidate_calls: list[dict[str, Any]] = []
        self.scopes = 0
        self.text_reads = 0
        # the owners each head read took
        self.head_owners: list[list[str]] = []
        # the owners each text read took
        self.read_owners: list[list[str]] = []
        self.rows: dict[str, dict[str, Any]] = {}
        # where each page of the samples the counts judge started, and its size
        self.counted_pages: list[tuple[str, int]] = []
        self.inserted: list[dict[str, Any]] = []
        self.noted: list[tuple[str, str, int]] = []
        self.starts = [A, B, C]
        self.starts_reads: list[tuple[str, str]] = []
        # the label scope each starts read was asked under; None for the caller's
        self.starts_labels: list[LabelScope | None] = []
        # what changes once a label is written, before the label's check reads it
        self.after_label: Callable[[], None] | None = None

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        w = self

        async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
            return w.source if (namespace, name) == (NS, w.source.name) else None

        async def live_mirrors(org: str, namespaces: Sequence[str]) -> dict[str, str]:
            return {NS: w.mirror} if w.mirror and NS in namespaces else {}

        async def links_open() -> bool:
            return w.gate

        async def read(src: KnowledgeSource) -> StoredProfile:
            return w.profile

        async def known_numbers(*_: Any) -> dict[str, int]:
            return {}

        async def sample_source_uris(
            org: str, ns: str, tag: str, n: int, *, labels: LabelScope | None = None
        ) -> list[str]:
            w.starts_reads.append((ns, tag))
            w.starts_labels.append(labels)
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
            # A draw's reads of the links wait on no other replica's writes.
            assert not sequential_reads_active()
            w.candidate_calls.append(
                {"asserter": asserter, "arms": list(arms), "drawn": list(drawn), "per": per}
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
            row = w.rows.get(sample_id)
            return dict(row) if row is not None and not row["removed"] else None

        async def insert_samples(rows: list[dict[str, Any]]) -> None:
            if w.fail_insert and rows:
                raise RuntimeError("insert failed")
            w.inserted += rows
            for r in rows:
                w.rows[r["sample_id"]] = r

        async def insert_label(row: dict[str, Any]) -> None:
            w.inserted.append(row)
            w.rows[row["sample_id"]] = row
            if w.after_label is not None:
                w.after_label()

        async def counted_samples(*audit: Any, after: str, limit: int) -> list[dict[str, Any]]:
            w.counted_pages.append((after, limit))
            held = sorted((dict(r) for r in w.rows.values()), key=lambda r: r["sample_id"])
            return [r for r in held if not r["removed"] and r["sample_id"] > after][:limit]

        async def check(candidates: list[dict[str, str]], *, live: bool = True) -> list[Admitted]:
            return [
                Admitted(NS, c, {"version": 1})
                for c in candidates
                if c["source_uri"] not in w.hidden
            ]

        async def confirm(items: list[Admitted]) -> list[Admitted]:
            return items

        plan = SimpleNamespace(
            check=check,
            confirm=confirm,
            discoverable=lambda item: item.candidate["source_uri"] not in w.unlisted,
            sources={},
        )

        async def scope_for(org: str, namespace: str, **_: Any) -> LinkScope:
            w.scopes += 1
            # The (mirror, source) pairs as `source_access.prepare` binds them: only under a
            # per-item scope that serves items, and for no audience that narrows the read.
            serves = per_item_scope.current().items is per_item_scope.Items.ADMITTED
            serves = serves and not reach.narrowed()
            plan.sources = {(w.mirror, sid): NS for sid in w.bound} if w.mirror and serves else {}
            mirrored = tuple(sorted({m for m, _ in plan.sources}))
            return LinkScope(org, (NS,), 0, plan, mirrored, w.labels, EVERY_EXTRACTOR)  # type: ignore[arg-type]

        async def head_columns(
            org: str, ns: str, uris: list[str], cols: Any, *, deleted: bool
        ) -> dict:
            """The heads as the store selects them: the address, version and deletion,
            then the columns asked for alone."""
            w.head_owners.append(list(uris))
            out = {}
            for u in uris:
                if (doc := w.docs.get(u)) is None:
                    continue
                row = {
                    "source_uri": u,
                    "namespace": ns,
                    "version": doc.version,
                    "superseded_at": None,
                    "title": doc.title,
                    "tags": doc.tags,
                    "revision": doc.revision,
                    "source_class": "",
                    "actor": "",
                    "input_namespaces": [],
                    "label_set_id": 0,
                    "reach_removed": list(w.removed.get(u, ())),
                }
                out[u] = {c: row[c] for c in ("source_uri", "version", "superseded_at", *cols)}
            return out

        async def readable(
            org: str, targets: Iterable[tuple[str, str]], **_: Any
        ) -> set[tuple[str, str]]:
            # A mirror opens to no token (`authz.check_authorized`).
            return {t for t in targets if t[1] not in w.hidden and not is_reserved_name(t[0])}

        async def resolve(
            scope: Any, ends: Mapping[str, Any], owners: Any = (), **_: Any
        ) -> tuple[dict[str, Resolved], dict[Any, Any]]:
            found = {
                k: Resolved(
                    e.address,
                    NS,
                    NS,
                    e.address,
                    "live",
                    title=e.address,
                    copies=w.end_copies.get(e.address, ()),
                )
                for k, e in ends.items()
                if e.address not in w.hidden
            }
            return found, {}

        async def get_many_by_uris(org: str, ns: str, uris: list[str]) -> list[DocumentRow]:
            w.text_reads += 1
            w.read_owners.append(list(uris))
            return [w.docs[u] for u in uris if u in w.docs]

        monkeypatch.setattr(sources_store, "get_source", get_source)
        monkeypatch.setattr(mirrors, "live_mirrors", live_mirrors)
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
            ("counted_samples", counted_samples),
        ):
            monkeypatch.setattr(store, name, fn)
        monkeypatch.setattr(item_links_read, "scope_for", scope_for)
        monkeypatch.setattr(link_targets, "readable_rows", readable)
        monkeypatch.setattr(item_links_read, "resolve", resolve)
        monkeypatch.setattr(documents_store, "head_columns", head_columns)
        monkeypatch.setattr(documents_store, "get_many_by_uris", get_many_by_uris)
        monkeypatch.setattr(link_audits, "Proofs", lambda plan, items: (plan, items))
        monkeypatch.setattr(source_publication, "retain", w.retained.append)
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
    # A person's own call over HTTP, as the dashboard makes it.
    with acting_as(PERSON), over_http():
        yield w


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
    # Its origin is not stored: the profile names the current version's alone.
    assert (earlier.version, earlier.serving, earlier.origin) == (1, "lead", None)
    assert earlier.labels_to_promote is None


async def test_status_answers_before_the_gate_and_sample_waits(world: World) -> None:
    world.gate = False
    status = await link_audits.handle_knowledge_links_audit(_input())
    assert (status.version, status.labels, status.labels_to_promote, status.lower_bound) == (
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

    # The version holds one sample, so the draw opens the second start and the third,
    # then the first in place of the two that read to the end, which takes both samples
    # still wanted and reads to the end too; a link drawn already, or examined in a round
    # before, is not read again. Every arm reads PER_START links for each sample of the
    # round's largest share.
    assert world.candidate_calls == [
        {
            "asserter": ASSERTER,
            "arms": [Position(B), Position(C)],
            "drawn": ["00000000000000aa"],
            "per": link_audits.PER_START,
        },
        {
            "asserter": ASSERTER,
            "arms": [Position(A)],
            "drawn": ["00000000000000aa", "00000000000000b1"],
            "per": 2 * link_audits.PER_START,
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


def test_a_span_is_cut_from_the_title_and_body_as_one_text() -> None:
    """Every window of the text a span counts in, the title, a blank line and the body, is
    cut from the title and the body as from the three joined."""
    doc = _doc(A, "OPS-7 fails", "Blocked by OPS-7.")
    whole = "OPS-7 fails\n\nBlocked by OPS-7."
    windows = [(i, j) for i in range(len(whole) + 2) for j in range(i, len(whole) + 3)]
    assert [w for w in windows if link_audits._joined(doc, *w) != whole[w[0] : w[1]]] == []


async def test_a_draw_spreads_its_samples_over_the_starts(world: World) -> None:
    """Each start's owner holds four readable links. A draw keeps one sample from each
    start it opens, and the next draw, the first one's samples labelled, opens the starts
    past them, so every start gives a sample before one gives a second."""
    owners = [f"https://tracker.example.com/OPS/{100 + i}" for i in range(6)]
    refs = [f"OPS-{200 + j}" for j in range(4)]
    world.docs = {u: _doc(u, "Ticket", f"Blocked by {', '.join(refs)}.") for u in owners}
    world.candidates = [
        _link(u, f"https://tracker.example.com/OPS/{200 + j}", f"{i:08x}{j:08x}")
        for i, u in enumerate(owners)
        for j in range(len(refs))
    ]
    world.starts = owners

    first = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=4))
    for row in world.rows.values():
        row["label"] = "correct"
    second = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=4))

    assert [s.owner.address for s in first.samples] == owners[:4]
    assert [s.owner.address for s in second.samples] == [*owners[4:], *owners[:2]]
    # One arm a sample, in one statement a draw.
    assert [len(c["arms"]) for c in world.candidate_calls] == [4, 4]


async def test_a_draw_from_fewer_starts_than_samples_keeps_the_count_asked(
    world: World,
) -> None:
    """One start's owner holds twelve readable links and a call asks ten samples. Fails
    when each arm keeps one sample a round, so the call answers one a round, three in
    all, while undrawn links remain."""
    owner = "https://tracker.example.com/OPS/100"
    refs = [f"OPS-{200 + j}" for j in range(12)]
    world.docs = {owner: _doc(owner, "Ticket", f"Blocked by {', '.join(refs)}.")}
    world.candidates = [
        _link(owner, f"https://tracker.example.com/OPS/{200 + j}", f"{j:016x}")
        for j in range(len(refs))
    ]
    world.starts = [owner]

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=10))

    assert len({s.sample_id for s in answer.samples}) == 10
    assert {s.owner.address for s in answer.samples} == {owner}
    # One arm takes the ten in one statement, reading PER_START links for each.
    assert [len(c["arms"]) for c in world.candidate_calls] == [1]
    assert [c["per"] for c in world.candidate_calls] == [10 * link_audits.PER_START]


async def test_a_draw_that_does_not_divide_over_the_starts_gives_the_first_arm_one_more(
    world: World,
) -> None:
    """Two starts' owners hold three readable links each and a call asks three samples.
    The first arm keeps two and the second one, in one statement that reads PER_START
    links for each sample of the larger share. Fails when no arm takes the sample past
    the even share, which leaves it to a second round, or when the statement reads for
    the smaller share."""
    owners = [f"https://tracker.example.com/OPS/{100 + i}" for i in range(2)]
    refs = [f"OPS-{200 + j}" for j in range(3)]
    world.docs = {u: _doc(u, "Ticket", f"Blocked by {', '.join(refs)}.") for u in owners}
    world.candidates = [
        _link(u, f"https://tracker.example.com/OPS/{200 + j}", f"{i:08x}{j:08x}")
        for i, u in enumerate(owners)
        for j in range(len(refs))
    ]
    world.starts = owners

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=3))

    assert sorted(s.owner.address for s in answer.samples) == [owners[0], owners[0], owners[1]]
    assert [(len(c["arms"]), c["per"]) for c in world.candidate_calls] == [
        (2, 2 * link_audits.PER_START)
    ]


async def test_the_starts_of_a_draw_are_the_same_under_every_label_scope(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draw's starts are its source's, read under the plain filter of the namespace and
    kept for every caller, so the draws of callers whose label scopes differ walk one ring
    of starts and spread their samples over it. Fails when the starts read takes the
    caller's label scope: a caller whose scope leaves out a start's row would draw from
    another ring."""
    held = [LabelScope(targets=(NS,))]

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return dataclasses.replace(held[0], targets=targets)

    monkeypatch.setattr(label_scope, "_loader", load)
    tag = "source:tickets"
    assert await link_audits._draw_starts(SRC, NS, tag) == (A, B, C)
    held[0] = LabelScope(targets=(NS,), unheld={NS: ("finance#0:default_label",)})
    assert await link_audits._draw_starts(SRC, NS, tag) == (A, B, C)
    assert world.starts_reads == [(NS, tag)]
    assert world.starts_labels == [label_scope.every_row(NS)]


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


def _hiding(doc: DocumentRow, passage: str) -> DocumentRow:
    """`doc` with `passage` of its text marked as one its file hid (`vanish`), which no
    person showed to agents."""
    at = doc.content.index(passage)
    span = hidden_text.HiddenSpan(
        hidden_text.passage_sha256(passage), "vanish", "", at, at + len(passage)
    )
    return doc.model_copy(
        update={"hidden_json": hidden_text.spans_json([span], checked=True), "hidden_checked": 1}
    )


async def test_the_match_is_found_in_the_text_a_read_serves(world: World) -> None:
    """The extractor runs over the text the derive reads, without the passages a read
    leaves out: a link only such a passage states, which the derive does not give, is
    not drawn, and a match past one is cut from the stored text at its stored place, not
    at the first match in the stored text, inside the passage."""
    passage = "Waits on OPS-7."
    only = _hiding(_doc(A, "Login fails", f"Slow.\n\n{passage}\n\nStill slow."), passage)
    after = _hiding(_doc(B, "Login fails", f"{passage}\n\nBlocked by OPS-7."), passage)
    world.docs = {A: only, B: after, TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [
        _link(A, sample_id="00000000000000a1"),
        _link(B, sample_id="00000000000000b1"),
    ]

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=2))

    [shown] = answer.samples
    assert shown.from_.address == B and shown.span is not None
    at = len("Login fails\n\n") + after.content.index("Blocked by OPS-7") + len("Blocked by ")
    assert (shown.span.start, shown.span.end, shown.span.text) == (at, at + 5, "OPS-7")


async def test_a_revised_owner_is_cut_again_or_its_sample_retired(world: World) -> None:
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
    # drawn beside it, and B, retired, leaves the unlabelled count.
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
    retired = world.rows["00000000000000b1"]
    assert (retired["removed"], retired["version"]) == (1, store.SAMPLE_VERSION + 1)
    assert again.unlabelled == 2

    # B asserts the link again; once the arms expire, a draw takes it above the retired row.
    world.docs[B] = _doc(B, "Slow page", "Back to OPS-7.", revision=6)
    link_audits._arms.clear()
    roomy = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=5))
    assert [s.sample_id for s in roomy.samples] == [
        f"00000000000000{n}" for n in ("a1", "c1", "b1")
    ]
    back = world.rows["00000000000000b1"]
    assert (back["removed"], back["version"], back["owner_revision"]) == (
        0,
        store.SAMPLE_VERSION + 2,
        6,
    )


async def test_gone_samples_are_retired_and_a_call_reads_a_bounded_few(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Samples left unlabelled whose owner was deleted or whose match is gone are retired
    by the call that finds them, the match gone answered last with no text while room is
    left, so the next call does not read them again; samples the caller cannot read cost
    a call's walk at most one batch past those its count takes. The answer's counts then
    judge the samples left waiting, owners only, and count the one the caller reads."""
    monkeypatch.setattr(link_audits, "_TEXT_BATCH", 2)
    deleted, edited, hidden, also_hidden, readable = (
        f"https://tracker.example.com/OPS/{n}" for n in (11, 12, 13, 14, 15)
    )
    span = (len("Ticket\n\nBlocked by "), len("Ticket\n\nBlocked by OPS-7"))
    for n, u in enumerate((deleted, edited, hidden, also_hidden, readable), 1):
        world.docs[u] = _doc(u, "Ticket", "Blocked by OPS-7.")
        drawn = _link(u, sample_id=f"00000000000000a{n}")
        world.rows[drawn["sample_id"]] = _stored(drawn, 4, span)
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    del world.docs[deleted]
    world.docs[edited] = _doc(edited, "Ticket", "Fixed, nothing to see.", revision=5)
    world.hidden = {hidden, also_hidden}

    first = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    # Two batches for a count of one: the walk reads no text of the readable sample
    # behind them; the counts' read follows.
    left = [hidden, also_hidden, readable]
    assert world.head_owners == [[deleted, edited], [hidden, also_hidden], left]
    assert world.read_owners == [[edited]]
    [stale] = first.samples
    assert (stale.sample_id, stale.span, stale.stale) == ("00000000000000a2", None, True)
    assert [world.rows[f"00000000000000a{n}"]["removed"] for n in range(1, 6)] == [1, 1, 0, 0, 0]
    assert first.unlabelled == 1

    world.head_owners.clear()
    second = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert world.head_owners == [[hidden, also_hidden], [readable], left]
    assert [s.sample_id for s in second.samples] == ["00000000000000a5"]


async def test_receipts_name_only_the_samples_answered(world: World) -> None:
    """Three drawn samples wait unlabelled: an answer of one shows that owner's text and
    records its receipt alone, and draws nothing."""
    world.docs = {u: _doc(u, f"Ticket {u[-1]}", "Blocked by OPS-7.") for u in (A, B, C)}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    span = (len("Ticket 1\n\nBlocked by "), len("Ticket 1\n\nBlocked by OPS-7"))
    for n, u in (("a1", A), ("b1", B), ("c1", C)):
        drawn = _link(u, sample_id=f"00000000000000{n}")
        world.rows[drawn["sample_id"]] = _stored(drawn, 4, span)

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    [shown] = answer.samples
    assert shown.sample_id == "00000000000000a1" and shown.span is not None
    assert world.noted == [(NS, A, 4)]
    assert world.candidate_calls == []


async def test_a_withheld_owner_s_sample_waits_until_it_is_served(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sample whose owner a read of the namespace leaves out is neither shown, retired
    nor counted, and the owner is not read: the sample is answered and counted again once
    it is served."""
    world.docs = {u: _doc(u, f"Ticket {u[-1]}", "Blocked by OPS-7.") for u in (A, B)}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    span = (len("Ticket 1\n\nBlocked by "), len("Ticket 1\n\nBlocked by OPS-7"))
    for n, u in (("a1", A), ("b1", B)):
        drawn = _link(u, sample_id=f"00000000000000{n}")
        world.rows[drawn["sample_id"]] = _stored(drawn, 4, span)
    withheld = {A}

    async def served(org: str, namespace: str, uris: Iterable[str], **_: Any) -> list[str]:
        return [u for u in uris if u not in withheld]

    monkeypatch.setattr(copy_freshness, "served", served)

    held = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert [s.sample_id for s in held.samples] == ["00000000000000b1"]
    # The walk's head read, then the counts'.
    assert world.head_owners == [[B], [B]] and world.read_owners == [[B]]
    assert world.rows["00000000000000a1"]["removed"] == 0
    assert held.unlabelled == 1
    withheld.clear()
    again = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert [s.sample_id for s in again.samples] == ["00000000000000a1"]
    assert again.unlabelled == 2


async def test_waiting_samples_are_read_until_the_count_is_held(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The samples waiting unlabelled are read a batch at a time, in sample-id order, until
    a call holds as many as it answers: a call for one reads the first batch alone, so its
    cost follows the count rather than the samples waiting."""
    monkeypatch.setattr(link_audits, "_TEXT_BATCH", 2)
    world.docs = {u: _doc(u, f"Ticket {u[-1]}", "Blocked by OPS-7.") for u in (A, B, C)}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    span = (len("Ticket 1\n\nBlocked by "), len("Ticket 1\n\nBlocked by OPS-7"))
    for n, u in (("a1", A), ("b1", B), ("c1", C)):
        drawn = _link(u, sample_id=f"00000000000000{n}")
        world.rows[drawn["sample_id"]] = _stored(drawn, 4, span)

    one = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert [s.sample_id for s in one.samples] == ["00000000000000a1"]
    assert world.read_owners == [[A, B]]
    world.read_owners.clear()
    every = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=3))
    assert [s.sample_id for s in every.samples] == [
        f"00000000000000{n}" for n in ("a1", "b1", "c1")
    ]
    assert world.read_owners == [[A, B], [C]] and world.candidate_calls == []


# --- what a sample the caller cannot read leaves on the request ---------------------------

# An end no read lets the caller read.
HIDDEN_END = "https://tracker.example.com/OPS/99"
# A removal entry the caller does not hold.
FINANCE = "eng#1:finance"


def _statement(rows: int) -> None:
    """One statement of the request that read `rows` rows (`request_work.note_ch_summary`)."""
    request_work.note_ch_summary({"read_rows": rows, "read_bytes": 64 * rows, "elapsed_ns": 10**6})


@dataclasses.dataclass(frozen=True)
class _Figures:
    """What one call leaves: its answer, and the request's `Server-Timing` and ledger row
    figures."""

    answer: Any
    timing: str
    ledger: dict[str, str]


def _counting(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each read and write the audit sends notes one statement of the request, of as many
    rows as it is keyed by, answers or reads past, as the store's summaries would: the
    read of every sample of the version and of each page of those its counts judge the
    version's rows, the read of one sample the row it answers, and the read of the source
    one row."""

    async def get_source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
        _statement(1)
        return world.source if (namespace, name) == (NS, world.source.name) else None

    async def served(org: str, namespace: str, uris: Iterable[str], **_: Any) -> list[str]:
        held = list(uris)
        _statement(len(held))
        return held

    samples, candidates, live_samples = store.samples, store.candidates, store.live_samples
    insert_samples, sample, judged = store.insert_samples, store.sample, store.counted_samples
    head_columns, get_many = documents_store.head_columns, documents_store.get_many_by_uris
    readable, resolve = link_targets.readable_rows, item_links_read.resolve

    async def counted_samples(*audit: Any) -> list[dict[str, Any]]:
        _statement(len(world.rows))
        return await samples(*audit)

    async def counted_candidates(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        found = await candidates(*args, **kw)
        _statement(len(found))
        return found

    async def counted_live(org: str, ns: str, asserter: str, owners: Sequence[str]) -> set[str]:
        _statement(len(owners))
        return await live_samples(org, ns, asserter, owners)

    async def counted_insert(rows: list[dict[str, Any]]) -> None:
        _statement(len(rows))
        await insert_samples(rows)

    async def counted_judged(*audit: Any, after: str, limit: int) -> list[dict[str, Any]]:
        _statement(len(world.rows))
        return await judged(*audit, after=after, limit=limit)

    async def counted_sample(*audit: Any) -> dict[str, Any] | None:
        found = await sample(*audit)
        _statement(int(found is not None))
        return found

    async def counted_heads(
        org: str, ns: str, uris: list[str], cols: Any, **kw: Any
    ) -> dict[str, dict[str, Any]]:
        _statement(len(uris))
        return await head_columns(org, ns, uris, cols, **kw)

    async def counted_texts(org: str, ns: str, uris: list[str]) -> list[DocumentRow]:
        _statement(len(uris))
        return await get_many(org, ns, uris)

    async def counted_readable(
        org: str, targets: Iterable[tuple[str, str]]
    ) -> set[tuple[str, str]]:
        wanted = set(targets)
        _statement(len(wanted))  # the gate's checks and the withheld copies' read
        return await readable(org, wanted)

    async def counted_resolve(scope: Any, ends: Mapping[str, Any], *a: Any, **kw: Any) -> Any:
        _statement(len(ends))  # the alias, head and check reads of the ends
        return await resolve(scope, ends, *a, **kw)

    monkeypatch.setattr(sources_store, "get_source", get_source)
    monkeypatch.setattr(copy_freshness, "served", served)
    for name, fn in (
        ("samples", counted_samples),
        ("candidates", counted_candidates),
        ("live_samples", counted_live),
        ("insert_samples", counted_insert),
        ("counted_samples", counted_judged),
        ("sample", counted_sample),
    ):
        monkeypatch.setattr(store, name, fn)
    monkeypatch.setattr(documents_store, "head_columns", counted_heads)
    monkeypatch.setattr(documents_store, "get_many_by_uris", counted_texts)
    monkeypatch.setattr(link_targets, "readable_rows", counted_readable)
    monkeypatch.setattr(item_links_read, "resolve", counted_resolve)


async def _figures(world: World, call: KnowledgeLinksAuditInput) -> _Figures:
    """The answer of `call`, or what it raised, and the figures its request leaves, as an
    HTTP request of its own."""
    with request_work.http_owner({}):
        bag = request_work.begin()
        try:
            answer: Any = await link_audits.handle_knowledge_links_audit(call)
        except LoomServerError as e:
            answer = (type(e).__name__, str(e))
        return _Figures(
            answer, server_timing_header(9, 8, narrowed=False), request_work_columns(bag)
        )


def _fresh(world: World) -> None:
    """No sample stored, no draw position held and nothing recorded: a call after this
    runs as the version's first."""
    for cache in (link_audits._arms, link_audits._starts):
        cache.clear()
    world.rows.clear()
    world.inserted.clear()
    world.noted.clear()
    world.candidate_calls.clear()


def _with_unreadable(
    world: World, how: str, control: Literal["hidden", "retired", "absent"]
) -> KnowledgeLinksAuditInput:
    """A world where the caller reads OPS-1's link to OPS-7 and, under `hidden`, a sample or
    link it cannot read lies beside it: a waiting sample whose owner carries a removal the
    caller does not hold (`owner`), a waiting sample whose other end it cannot read
    (`end`), or a live link of the version whose owner carries that removal, which a draw
    examines in the round that keeps OPS-1's (`drawn`). Under `retired` that waiting sample
    is stored retired, which the walk and the unlabelled count pass over, so the version
    holds as many rows either way; under `absent` it is not stored. A draw's world under
    either holds no such link. The call a sample takes there."""
    _fresh(world)
    world.docs = {u: _doc(u, f"Ticket {u[-1]}", "Blocked by OPS-7.") for u in (A, B, C)}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    world.removed = {B: (FINANCE,)}
    world.labels = LabelScope(targets=(NS,), unheld={NS: (FINANCE,)})
    world.hidden = {HIDDEN_END}
    span = (len("Ticket 1\n\nBlocked by "), len("Ticket 1\n\nBlocked by OPS-7"))
    readable = _link(A, sample_id="00000000000000a1")
    if how == "drawn":
        world.starts = [A, B]
        hidden = control == "hidden"
        world.candidates = [readable, *([_link(B, sample_id="00000000000000b1")] * hidden)]
        return _input(action="sample", count=2)
    unread = _link(B, sample_id="00000000000000b1")
    if how == "end":
        unread = _link(C, HIDDEN_END, sample_id="00000000000000c1")
    world.rows[readable["sample_id"]] = _stored(readable, 4, span)
    stored = _stored(unread, 4, span)
    if control == "hidden":
        world.rows[unread["sample_id"]] = stored
    elif control == "retired":
        world.rows[unread["sample_id"]] = store.retired_row(stored)
    return _input(action="sample", count=1)


@pytest.mark.parametrize("how", ["owner", "end", "drawn"])
async def test_a_sample_the_caller_cannot_read_moves_no_figure_of_the_request(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when the reads that judge the samples a call walks, or the read of the label
    counts, count in its request: a waiting sample whose owner or other end the caller
    cannot read, or a link of the version whose owner it cannot read that a draw
    examines, would add its owner's head, withheld-copies and liveness reads, the gate's
    check, its ends' resolution and the rows the counts read past it to the request's
    `Server-Timing` and ledger row, which a world that holds a retired sample in its place,
    or nothing, leaves alone. The caller is served the same samples and counts in each,
    and the read of the source still counts."""
    _counting(world, monkeypatch)

    without = await _figures(world, _with_unreadable(world, how, "retired"))
    got = await _figures(world, _with_unreadable(world, how, "hidden"))

    assert [s.sample_id for s in got.answer.samples] == ["00000000000000a1"]
    assert got.answer.samples == without.answer.samples
    assert (got.timing, got.ledger) == (without.timing, without.ledger)
    # The source's read.
    assert got.ledger["out_ch_statements"] == "1"
    if how != "drawn":
        # A draw's world without the link is the retired one: it stores no sample beside it.
        absent = await _figures(world, _with_unreadable(world, how, "absent"))
        assert absent.answer.samples == got.answer.samples
        assert (got.timing, got.ledger) == (absent.timing, absent.ledger)
        assert got.answer.unlabelled == without.answer.unlabelled == absent.answer.unlabelled == 1


async def test_a_batch_of_samples_the_caller_cannot_read_moves_no_figure_of_the_request(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a call's walk over the waiting samples counts in its request: a waiting
    sample the caller cannot read, between two it reads, puts the second in a batch of
    its own, so the owners' text is read in two statements where a world that holds a
    retired sample in its place reads it in one."""
    monkeypatch.setattr(link_audits, "_TEXT_BATCH", 2)
    _counting(world, monkeypatch)
    span = (len("Ticket 1\n\nBlocked by "), len("Ticket 1\n\nBlocked by OPS-7"))

    async def walk(hidden: bool) -> _Figures:
        _with_unreadable(world, "owner", "hidden" if hidden else "retired")
        world.rows["00000000000000c1"] = _stored(_link(C, sample_id="00000000000000c1"), 4, span)
        return await _figures(world, _input(action="sample", count=2))

    without, got = await walk(False), await walk(True)

    assert [s.sample_id for s in got.answer.samples] == ["00000000000000a1", "00000000000000c1"]
    assert got.answer.samples == without.answer.samples
    assert world.read_owners[-2:] == [[A], [C]]
    assert (got.timing, got.ledger) == (without.timing, without.ledger)


# --- what an answer counts ----------------------------------------------------------------

_COUNTS = ("labels", "correct", "incorrect", "unlabelled")
# The fields that are the version's, whoever reads them.
_VERSION_S = {"serving", "verdict"}


@pytest.mark.parametrize("action", ["status", "label"])
@pytest.mark.parametrize("how", ["owner", "end"])
async def test_an_answer_is_the_same_whether_or_not_a_hidden_labelled_sample_is_stored(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str, action: str
) -> None:
    """Fails when an answer takes a sample whose owner or other end the caller cannot read:
    a version that holds one labelled incorrect beside the caller's labelled sample would
    answer `labels` 2 and `incorrect` 1 where a version without it answers 1 and 0, and an
    interval or a count of labels to promote taken over both labels would invert to the
    hidden one. Every field but the serving state and the verdict, and the request's
    figures, are the same in both worlds, a status or a label alike."""
    _counting(world, monkeypatch)
    unread = "00000000000000b1" if how == "owner" else "00000000000000c1"

    async def call(hidden: bool) -> _Figures:
        _with_unreadable(world, how, "hidden" if hidden else "absent")
        if hidden:
            world.rows[unread]["label"] = "incorrect"
        if action == "status":
            world.rows["00000000000000a1"]["label"] = "correct"
            return await _figures(world, _input())
        label = _input(action="label", sample_id="00000000000000a1", label="correct")
        return await _figures(world, label)

    without, got = await call(False), await call(True)

    assert [getattr(got.answer, f) for f in _COUNTS] == [1, 1, 0, 0]
    assert got.answer.model_dump(exclude=_VERSION_S) == without.answer.model_dump(
        exclude=_VERSION_S
    )
    assert (got.answer.labels_to_promote, got.answer.lower_bound) == (
        72,
        pytest.approx(0.2065, abs=1e-4),
    )
    assert (got.timing, got.ledger) == (without.timing, without.ledger)


async def test_a_status_that_misses_the_serving_index_moves_no_figure_with_a_hidden_label(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the serving index that a status call's link scope misses is read in the
    call's request: the read counts every label of the org (`store.org_label_counts`),
    the label of a sample the caller cannot read too, so a version that holds one would
    add the rows it reads to the request's `Server-Timing` and ledger row where a version
    without it does not. Each world's index read counts the labels that world stores; the
    answers, but the serving state and the verdict, and the figures are the same."""
    _counting(world, monkeypatch)
    scope_of = item_links_read.scope_for
    index_labels: list[tuple[int, int]] = []

    async def scope_for(org: str, namespace: str, **kw: Any) -> LinkScope:
        # The downgrade read from the org's serving index, as `_scope_of` binds it.
        scope = await scope_of(org, namespace, **kw)
        return dataclasses.replace(scope, downgraded=await link_audits.downgrade_for(org, [NS]))

    async def index_sources_of(org: str) -> list[KnowledgeSource]:
        _statement(1)
        return [SRC]

    async def read_org(org: str, sources: Sequence[KnowledgeSource]) -> dict[str, StoredProfile]:
        _statement(len(sources))
        return {s.source_id: PROFILES[s.source_id] for s in sources}

    def labelled(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The statement's answer over the samples the world stores, of as many rows as
        it reads."""
        live = [r for r in world.rows.values() if not r["removed"]]
        _statement(len(live))
        labels = [str(r["label"]) for r in live]
        counts = (labels.count("correct"), labels.count("incorrect"))
        index_labels.append(counts)
        return [_counts(NS, "tickets", "ticket_refs", 2, *counts)]

    labels_ch = RecordingCH().on("FROM loom.link_audit_labels", labelled)
    org_label_counts = store.org_label_counts
    monkeypatch.setattr(item_links_read, "scope_for", scope_for)
    monkeypatch.setattr(sources_store, "index_sources_of", index_sources_of)
    monkeypatch.setattr(source_profile, "read_org", read_org)
    monkeypatch.setattr(
        store,
        "org_label_counts",
        lambda org: org_label_counts(org, ch=labels_ch),  # type: ignore[arg-type]
    )

    async def call(hidden: bool) -> _Figures:
        link_audits._serving.clear()
        _with_unreadable(world, "owner", "hidden" if hidden else "absent")
        world.rows["00000000000000a1"]["label"] = "correct"
        if hidden:
            world.rows["00000000000000b1"]["label"] = "incorrect"
        return await _figures(world, _input())

    without, got = await call(False), await call(True)

    assert index_labels == [(1, 0), (1, 1)]
    assert [getattr(got.answer, f) for f in _COUNTS] == [1, 1, 0, 0]
    assert got.answer.model_dump(exclude=_VERSION_S) == without.answer.model_dump(
        exclude=_VERSION_S
    )
    assert (got.timing, got.ledger) == (without.timing, without.ledger)
    # The source's read.
    assert got.ledger["out_ch_statements"] == "1"


async def test_a_hidden_sample_on_an_earlier_page_moves_no_field_of_the_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the samples the counts judge are cut at a bound before the check drops
    the hidden ones: a hidden sample that sorts before a readable one would push it past
    the bound. The version is read a page at a time to its last sample, so the caller's two
    readable samples count whether or not a hidden one lies on the first page, and the
    request's figures are the same."""
    monkeypatch.setattr(link_audits, "COUNT_PAGE", 2)
    _counting(world, monkeypatch)
    span = (len("Ticket 1\n\nBlocked by "), len("Ticket 1\n\nBlocked by OPS-7"))

    async def call(hidden: bool) -> _Figures:
        # OPS-1's sample and, under `hidden`, OPS-2's, whose owner the caller cannot read.
        _with_unreadable(world, "owner", "hidden" if hidden else "absent")
        world.rows["00000000000000c1"] = _stored(_link(C, sample_id="00000000000000c1"), 4, span)
        for row in world.rows.values():
            row["label"] = "correct"
        return await _figures(world, _input())

    without, got = await call(False), await call(True)

    assert [getattr(got.answer, f) for f in _COUNTS] == [2, 2, 0, 0]
    assert got.answer.model_dump(exclude=_VERSION_S) == without.answer.model_dump(
        exclude=_VERSION_S
    )
    assert (got.timing, got.ledger) == (without.timing, without.ledger)
    assert world.counted_pages[-2:] == [("", 2), ("00000000000000b1", 2)]


async def test_the_serving_state_and_the_verdict_count_every_label_of_the_version(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the verdict leaves out the label of a sample the caller may not read:
    the version's links serve at one authority for every reader. At two labels and a floor
    of 0.3, a hidden correct label beside the caller's passes the version and serves its
    links strong; the counts and the interval stay the caller's, and no label promotes
    links that serve strong."""
    monkeypatch.setattr(settings, "knowledge_extractor_audit_min_labels", 2)
    monkeypatch.setattr(settings, "knowledge_extractor_precision_floor", 0.3)
    _with_unreadable(world, "owner", "hidden")
    for row in world.rows.values():
        row["label"] = "correct"

    hidden = await link_audits.handle_knowledge_links_audit(_input())
    del world.rows["00000000000000b1"]
    alone = await link_audits.handle_knowledge_links_audit(_input())

    assert (hidden.serving, hidden.verdict) == ("strong", "passing")
    assert (alone.serving, alone.verdict) == ("lead", "undecided")
    shared = {*_COUNTS, "lower_bound", "upper_bound"}
    assert hidden.model_dump(include=shared) == alone.model_dump(include=shared)
    assert (hidden.labels_to_promote, alone.labels_to_promote) == (None, 1)


async def test_no_label_is_left_to_promote_where_the_caller_s_own_labels_pass(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `labels_to_promote` answers a number where the caller's own labels pass an
    inline rule while a hidden label keeps the version's links leads: at two labels and a
    floor of 0.3, the caller's two correct labels pass and the version's three, one of them
    a hidden incorrect label, leave it undecided. The answer serves leads, its interval
    passes the floor, and no label is left for the samples the caller reads."""
    monkeypatch.setattr(settings, "knowledge_extractor_audit_min_labels", 2)
    monkeypatch.setattr(settings, "knowledge_extractor_precision_floor", 0.3)
    _labelled(world, [A, B, C])
    world.rows["0000000000000021"]["label"] = "incorrect"
    world.removed = {B: (FINANCE,)}
    world.labels = LabelScope(targets=(NS,), unheld={NS: (FINANCE,)})

    got = await link_audits.handle_knowledge_links_audit(_input())

    assert (got.serving, got.verdict) == ("lead", "undecided")
    assert [getattr(got, f) for f in _COUNTS] == [2, 2, 0, 0]
    assert got.lower_bound is not None and got.lower_bound >= 0.3
    assert got.labels_to_promote is None


D, E, F = (f"https://tracker.example.com/OPS/{n}" for n in (4, 5, 6))


@pytest.mark.parametrize(
    ("correct", "incorrect", "readable"),
    [
        pytest.param([A], [B, C], [A], id="own_labels_below_min_labels"),
        pytest.param([A], [B, C], [], id="no_own_label"),
        pytest.param([A, B, C], [D, E, F], [A, B, C], id="own_labels_not_below_the_floor"),
    ],
)
async def test_no_label_is_left_to_promote_where_a_shipped_rule_s_own_labels_are_not_below_the_floor(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    correct: list[str],
    incorrect: list[str],
    readable: list[str],
) -> None:
    """Fails when `labels_to_promote` answers a number for a shipped rule whose version is
    below the floor while the caller's own labels are not: at three labels and the default
    floor, hidden incorrect labels put the version below it, and the caller's own labels,
    fewer than three, none, or three correct ones whose interval does not reach the floor,
    would serve its links strong. The answer serves leads, below the floor, with no label
    left for the samples the caller reads, where the version's own labels would need some."""
    monkeypatch.setattr(settings, "knowledge_extractor_audit_min_labels", 3)
    world.profile = DEFAULTS
    _labelled(world, [*correct, *incorrect])
    for u in incorrect:
        world.rows[f"00000000000000{u[-1]}1"]["label"] = "incorrect"
    world.removed = {u: (FINANCE,) for u in [*correct, *incorrect] if u not in readable}
    world.labels = LabelScope(targets=(NS,), unheld={NS: (FINANCE,)})

    got = await link_audits.handle_knowledge_links_audit(_input(extractor="closing_references"))

    mine = len([u for u in correct if u in readable])
    assert (got.origin, got.serving, got.verdict) == ("default", "lead", "below_floor")
    assert [getattr(got, f) for f in _COUNTS] == [mine, mine, 0, 0]
    assert got.labels_to_promote is None
    version = serving_of(
        "default",
        len(correct),
        len(incorrect),
        floor=settings.knowledge_extractor_precision_floor,
        min_labels=3,
    )
    assert version.labels_to_promote is not None


def _labelled(world: World, owners: Sequence[str]) -> None:
    """A sample of each of `owners`' links to OPS-7, labelled correct, each owner one the
    caller reads."""
    _fresh(world)
    world.docs = {u: _doc(u, f"Ticket {u[-1]}", "Blocked by OPS-7.") for u in owners}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    span = (len("Ticket 1\n\nBlocked by "), len("Ticket 1\n\nBlocked by OPS-7"))
    for u in owners:
        row = _stored(_link(u, sample_id=f"00000000000000{u[-1]}1"), 4, span)
        world.rows[row["sample_id"]] = {**row, "label": "correct"}


async def test_a_sample_whose_check_cannot_verify_counts_for_no_caller_and_marks_the_answer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the counts take a sample whose owner's check could not be verified, or
    when that check, which runs as private work, leaves the answer unmarked: the sample
    counts in none of the answer's counts, nor in its interval, and the answer is the
    server's."""
    _labelled(world, [A, B])
    readable = link_targets.readable_rows

    async def unverified(org: str, targets: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
        wanted = set(targets)
        if (NS, B) in wanted:
            fail_closed.note_answered_unverified()
        return await readable(org, wanted - {(NS, B)})

    monkeypatch.setattr(link_targets, "readable_rows", unverified)
    with request_work.http_owner({}):
        bag = request_work.begin()
        answer = await link_audits.handle_knowledge_links_audit(_input())

    assert [getattr(answer, f) for f in _COUNTS] == [1, 1, 0, 0]
    assert answer.labels_to_promote == 72
    assert bag.answered_unverified is True


async def test_the_counts_read_the_version_a_page_at_a_time_to_its_last_sample(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the counts stop at a bound short of the version's last sample, or read a
    page past one that held fewer than a page: each page starts past the last sample of the
    one before and is judged before the next is read."""
    monkeypatch.setattr(link_audits, "COUNT_PAGE", 2)
    _labelled(world, [A, B, C])

    answer = await link_audits.handle_knowledge_links_audit(_input())

    assert [getattr(answer, f) for f in _COUNTS] == [3, 3, 0, 0]
    assert world.counted_pages == [("", 2), ("0000000000000021", 2)]
    assert world.head_owners == [[A, B], [C]]


@pytest.mark.parametrize("how", ["no_items", "audience", "other_source"])
async def test_a_mirrored_sample_counts_only_where_the_plan_binds_its_source(
    world: World, how: str
) -> None:
    """Fails when the counts take a mirrored source's sample under a read plan that binds
    none of its copies, which no sample or label of the call reads: under a per-item scope
    that serves no item, for an audience, or with a plan that binds only another source of
    the mirror, the sample counts in nothing and the mirror is not read. The same caller,
    its source bound, counts it."""
    world.source, world.owner_ns, world.mirror = MIRRORED, MIRROR, MIRROR
    copy = mirror_uri(A, MIRRORED.source_id)
    tags = (source_id_tag(MIRRORED.source_id),)
    world.docs = {
        copy: _doc(copy, "Login fails", "Blocked by OPS-7.", tags=tags),
        TARGET: _doc(TARGET, "Root", "x"),
    }
    row = _stored({**_link(A, sample_id="00000000000000a1"), "owner_uri": copy}, 4, (0, 5))
    world.rows[row["sample_id"]] = {**row, "owner_namespace": MIRROR, "label": "correct"}

    with _left_out(world, how):
        left_out = await link_audits.handle_knowledge_links_audit(_input())
    assert [getattr(left_out, f) for f in _COUNTS] == [0, 0, 0, 0]
    assert world.head_owners == []

    counted = await link_audits.handle_knowledge_links_audit(_input())
    assert [getattr(counted, f) for f in _COUNTS] == [1, 1, 0, 0]


async def test_a_mirrored_source_is_drawn_from_its_mirror(world: World) -> None:
    """A mirrored source's links live in its namespace's mirror, under its id: the draw
    starts from the mirror's copies, admitted by their access list, reads its asserter
    there, and shows each owner by its address, the copy's suffix left out. The answer
    retains one proof over the copies its sample rests on, its owner's and its end's, so
    access to either that ends before it is sent refuses it."""
    world.source, world.owner_ns, world.mirror = MIRRORED, MIRROR, MIRROR
    copy = mirror_uri(A, MIRRORED.source_id)
    tags = (source_id_tag(MIRRORED.source_id),)
    world.docs = {
        copy: _doc(copy, "Login fails", "Blocked by OPS-7.", tags=tags),
        TARGET: _doc(TARGET, "Root", "x"),
    }
    target_copy = mirror_uri(TARGET, MIRRORED.source_id)
    world.end_copies = {
        TARGET: (Admitted(NS, {"namespace": MIRROR, "source_uri": target_copy}, {}),)
    }
    world.starts = [copy]
    world.candidates = [{**_link(A, sample_id="00000000000000a1"), "owner_uri": copy}]

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert world.starts_reads == [(MIRROR, source_id_tag(MIRRORED.source_id))]
    assert [c["asserter"] for c in world.candidate_calls] == [MIRRORED_ASSERTER]
    [shown] = answer.samples
    assert (shown.owner.address, shown.from_.address) == (A, A)
    assert shown.span is not None and shown.span.text == "OPS-7"
    [row] = world.inserted
    assert (row["namespace"], row["owner_namespace"], row["owner_uri"]) == (NS, MIRROR, copy)
    assert world.noted == [(MIRROR, copy, 4)]
    [(plan, held)] = world.retained
    assert plan is (await item_links_read.scope_for(ORG, NS)).plan
    assert sorted(a.candidate["source_uri"] for a in held) == sorted([copy, target_copy])
    # A copy the access list no longer admits is not drawn, and none of it is answered.
    link_audits._arms.clear()
    world.rows, world.hidden = {}, {copy}
    refused = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert refused.samples == [] and "Login fails" not in refused.model_dump_json()
    # In a namespace with no mirror the source holds no copy: nothing is drawn.
    world.mirror, world.rows, world.starts_reads = "", {}, []
    empty = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert empty.samples == [] and world.starts_reads == []


async def test_a_mirrored_sample_is_drawn_and_answered_only_of_a_copy_shown_to_its_caller(
    world: World,
) -> None:
    """An audit draws copies its caller did not name: an owner copy the access list admits
    that search and listing do not show the caller is not drawn, a sample drawn of it is
    answered and labelled as a missing one and is not retired, and the answer holds
    nothing of the copy. Shown to the caller, the copy's sample is drawn and answered."""
    world.source, world.owner_ns, world.mirror = MIRRORED, MIRROR, MIRROR
    copy = mirror_uri(A, MIRRORED.source_id)
    tags = (source_id_tag(MIRRORED.source_id),)
    world.docs = {
        copy: _doc(copy, "Login fails", "Blocked by OPS-7.", tags=tags),
        TARGET: _doc(TARGET, "Root", "x"),
    }
    world.starts = [copy]
    world.candidates = [{**_link(A, sample_id="00000000000000a1"), "owner_uri": copy}]
    world.unlisted = {copy}

    undrawn = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    assert undrawn.samples == [] and "Login fails" not in undrawn.model_dump_json()
    assert world.inserted == [] and world.noted == []
    assert [held for _, held in world.retained] == [()]  # the proof holds no copy
    link_audits._arms.clear()
    world.unlisted = set()
    [shown] = (await link_audits.handle_knowledge_links_audit(_input(action="sample"))).samples
    [row] = world.inserted
    world.unlisted = {copy}
    left_out = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert left_out.samples == [] and "Login fails" not in left_out.model_dump_json()
    label = _input(action="label", sample_id=shown.sample_id, label="correct")
    with pytest.raises(NotFoundError, match="no such audit"):
        await link_audits.handle_knowledge_links_audit(label)
    assert world.inserted == [row] and (row["removed"], row["label"]) == (0, "unlabelled")


async def test_a_mirrored_sample_call_run_again_answers_the_samples_drawn_and_draws_none(
    world: World,
) -> None:
    """A sample call that showed a mirrored copy keeps no stored answer, so the same call
    sent again runs the handler. The second run answers the samples the first drew, reads
    no link to draw from and stores no sample row, and each run retains the proof of the
    copies its answer rests on."""
    world.source, world.owner_ns, world.mirror = MIRRORED, MIRROR, MIRROR
    tags = (source_id_tag(MIRRORED.source_id),)
    copies = [mirror_uri(owner, MIRRORED.source_id) for owner in (A, B)]
    world.docs = {c: _doc(c, "Login fails", "Blocked by OPS-7.", tags=tags) for c in copies}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    world.starts = copies
    world.candidates = [
        {**_link(A, sample_id="00000000000000a1"), "owner_uri": copies[0]},
        {**_link(B, sample_id="00000000000000a2"), "owner_uri": copies[1]},
    ]
    request = _input(action="sample", count=2)

    first = await link_audits.handle_knowledge_links_audit(request)
    drawn, reads = list(world.inserted), len(world.candidate_calls)
    again = await link_audits.handle_knowledge_links_audit(request)

    assert [s.sample_id for s in first.samples] == ["00000000000000a1", "00000000000000a2"]
    assert again.samples == first.samples
    assert len(drawn) == 2 and world.inserted == drawn
    assert len(world.candidate_calls) == reads
    proved = [sorted(a.candidate["source_uri"] for a in held) for _, held in world.retained]
    assert proved == [sorted(copies), sorted(copies)]


_NO_ITEMS = per_item_scope.PerItemScope(per_item_scope.Items.NONE, per_item_scope.Rows.OWN)
# A group audience, bound as the gate binds the one a request names.
_GROUP = reach.Reach(org=ORG, audience=reach.Audience("group", name="g", sent="group:g"))


@contextlib.contextmanager
def _left_out(world: World, how: str) -> Iterator[None]:
    """Inside the block, a call whose read plan binds none of the mirrored source's
    copies: under a per-item scope that serves no item (`include_per_item` false or
    "own"), for an audience that narrows the read, or with the plan binding another
    source of the same mirror alone."""
    if how == "no_items":
        with per_item_scope.bound(_NO_ITEMS):
            yield
        return
    if how == "audience":
        with reach.bound(_GROUP):
            yield
        return
    bound, world.bound = world.bound, {OTHER_MIRRORED_ID}
    try:
        yield
    finally:
        world.bound = bound


@pytest.mark.parametrize("how", ["no_items", "audience", "other_source"])
async def test_a_mirrored_sample_is_withheld_unless_the_plan_binds_its_source(
    world: World, how: str
) -> None:
    """A mirrored source's samples are read only where the caller's read plan binds its
    copies, as `knowledge.get` answers a copy outside the plan as no document: under a
    per-item scope that serves no item, for an audience, or a plan that binds only another
    source of the mirror, none is drawn or shown, the mirror is not read, the draw's arms stay where
    they were, and a label of a sample drawn before answers as a missing one. The same
    caller, its source bound, is shown the sample."""
    world.source, world.owner_ns, world.mirror = MIRRORED, MIRROR, MIRROR
    copy = mirror_uri(A, MIRRORED.source_id)
    tags = (source_id_tag(MIRRORED.source_id),)
    world.docs = {
        copy: _doc(copy, "Login fails", "Blocked by OPS-7.", tags=tags),
        TARGET: _doc(TARGET, "Root", "x"),
    }
    world.starts = [copy]
    world.candidates = [{**_link(A, sample_id="00000000000000a1"), "owner_uri": copy}]

    with _left_out(world, how):
        left_out = await link_audits.handle_knowledge_links_audit(_input(action="sample"))
    assert left_out.samples == [] and "Login fails" not in left_out.model_dump_json()
    assert (world.starts_reads, world.candidate_calls, world.head_owners) == ([], [], [])
    assert world.inserted == [] and world.noted == [] and world.retained == []

    admitted = await link_audits.handle_knowledge_links_audit(_input(action="sample"))
    [shown] = admitted.samples
    assert shown.span is not None and shown.span.text == "OPS-7"

    label = _input(action="label", sample_id=shown.sample_id, label="correct")
    with _left_out(world, how), pytest.raises(NotFoundError, match="no such audit"):
        await link_audits.handle_knowledge_links_audit(label)
    assert [r["label"] for r in world.rows.values()] == ["unlabelled"]


async def test_the_answer_echoes_the_audience_the_request_names(world: World) -> None:
    """Fails when the op takes no `audience`, which the gate then never reads from the
    body, so the call is served for the caller alone, or when the answer leaves out the
    echo by which a client tells an answer kept to its audience; one sent with none
    carries no such key."""
    op = OPERATIONS_BY_NAME["knowledge.links.audit"]
    asked = _input(audience="group:g")
    assert asked.audience == _GROUP.audience.sent
    with reach.bound(_GROUP):
        answer = gates.echoed(op, await link_audits.handle_knowledge_links_audit(asked))
    assert answer.model_dump()["audience"] == "group:g"
    alone = gates.echoed(op, await link_audits.handle_knowledge_links_audit(_input()))
    assert "audience" not in alone.model_dump()


async def test_an_ordinary_sources_samples_are_served_under_a_scope_that_serves_no_item(
    world: World,
) -> None:
    """A per-item scope that serves no item leaves out mirrored copies alone: a source
    whose items are the namespace's own is sampled and labelled as under any other."""
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.starts = [A]
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    with per_item_scope.bound(_NO_ITEMS):
        answer = await link_audits.handle_knowledge_links_audit(_input(action="sample"))
        [shown] = answer.samples
        assert shown.span is not None and shown.span.text == "OPS-7"
        label = _input(action="label", sample_id=shown.sample_id, label="correct")
        labelled = await link_audits.handle_knowledge_links_audit(label)
    assert (labelled.correct, labelled.unlabelled) == (1, 0)


async def test_only_a_person_over_http_samples_or_labels(world: World) -> None:
    """Sample and label show stored item text, hidden passages too: an agent's admin token
    over HTTP, or a person's over MCP, is refused before any read, even of the source
    (the agent is refused for a source that does not exist, which a person is told is
    missing), and named as the act refused. Status answers counts, the interval and the
    serving state, no item text, to the agent too. A person's own HTTP call passes."""
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.starts = [A]
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    sample = _input(action="sample")
    label = _input(action="label", sample_id="00000000000000a1", label="correct")
    missing = _input(action="sample", source="board")
    with acting_as(AGENT):
        for call in (sample, label, missing):
            with pytest.raises(AuthInsufficientError) as refused:
                await link_audits.handle_knowledge_links_audit(call)
            assert refused.value.extra == {"reason": "person_only", "refused_action": "link_audit"}
        status = await link_audits.handle_knowledge_links_audit(_input())
    with over_http(False):
        for call in (sample, label):
            with pytest.raises(AuthInsufficientError) as refused:
                await link_audits.handle_knowledge_links_audit(call)
            assert refused.value.extra == {"reason": "person_only", "refused_action": "link_audit"}
    assert (world.starts_reads, world.candidate_calls, world.head_owners) == ([], [], [])
    assert world.inserted == [] and world.read_owners == []
    assert (status.version, status.labels) == (2, 0)

    with pytest.raises(NotFoundError, match="no source of that name"):
        await link_audits.handle_knowledge_links_audit(missing)
    [shown] = (await link_audits.handle_knowledge_links_audit(sample)).samples
    labelled = await link_audits.handle_knowledge_links_audit(label)
    assert shown.sample_id == "00000000000000a1" and labelled.correct == 1


def _reads(world: World) -> list[int]:
    """How many reads and writes of each kind the world has recorded."""
    kinds = (
        world.starts_reads,
        world.candidate_calls,
        world.head_owners,
        world.read_owners,
        world.inserted,
        world.noted,
    )
    return [len(kind) for kind in kinds]


async def test_a_sample_is_refused_where_a_field_class_is_hidden_from_the_request(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a sample reads the source, a link or an owner's text, or names a title,
    for a request a field class of the namespace is hidden from: an admin under an
    audience, or a person whose call runs through a bot or a trusted caller; or when the
    refusal names a value or a party of the request, differs for a source the namespace
    does not hold, or comes before the person check of an agent of a bot or of a bot a
    trusted caller carries; or when status, a label or the admin alone is refused for
    the class; or when a sample reads anything while the classes cannot be read."""
    title = "Call with ci@git.example"
    world.docs = {A: _doc(A, title, "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.starts = [A]
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    parties_world(monkeypatch, [Declaration(NS, "customer", "contact", "facet:tickets/customer")])
    sample = _input(action="sample")
    missing = _input(action="sample", source="board")
    requests = await requests_with_another_party(
        monkeypatch, "knowledge.links.audit", org=ORG, namespace=NS
    )
    named = ("ci@git.example", "helper", "group:g", "u1", "gateway")
    for auth, bound in requests:
        reason = "person_only" if process_caller(auth) else "field_class_not_granted"
        with acting_as(auth), reach.bound(bound), over_http():
            for call in (sample, missing):
                with pytest.raises(AuthInsufficientError) as refused:
                    await link_audits.handle_knowledge_links_audit(call)
                assert refused.value.extra["reason"] == reason
                if reason == "field_class_not_granted":
                    assert not any(word in refused.value.message for word in named)
            status = await link_audits.handle_knowledge_links_audit(_input())
        assert (status.version, status.labels) == (2, 0)
    # Refused before the source is read: no sample is drawn, no arm moves and no read
    # receipt is noted.
    assert _reads(world) == [0, 0, 0, 0, 0, 0]
    assert link_audits._arms.get((ORG, NS, ASSERTER)) is None

    [shown] = (await link_audits.handle_knowledge_links_audit(sample)).samples
    assert (shown.sample_id, shown.owner.title) == ("00000000000000a1", title)
    person, bound = next((a, b) for a, b in requests if not process_caller(a))
    label = _input(action="label", sample_id=shown.sample_id, label="correct")
    with acting_as(person), reach.bound(bound), over_http():
        labelled = await link_audits.handle_knowledge_links_audit(label)
    assert labelled.correct == 1

    async def unread(org: str) -> Any:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    before = _reads(world)
    with pytest.raises(field_masking.FieldClassesUnavailable):
        await link_audits.handle_knowledge_links_audit(sample)
    assert _reads(world) == before
    assert (await link_audits.handle_knowledge_links_audit(_input())).correct == 1


async def test_a_sample_notes_its_ends_rows_on_the_run_s_record(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an answered sample's ends go unnoted: an end found in the namespace's
    derived shadow, a labelled document whose title the sample serves, leaves its label
    set off the run's record, and a write drawn from the answer carries no label."""
    shadow = f"{NS}~derived"
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.starts = [A]
    world.candidates = [_link(A, sample_id="00000000000000a1")]

    async def resolve(
        scope: Any, ends: Mapping[str, Any], owners: Any = (), **_: Any
    ) -> tuple[dict[str, Resolved], dict[Any, Any]]:
        """The link's `to` end labelled in the shadow, every other end in the namespace."""
        found = {
            k: Resolved(
                e.address, shadow, NS, e.address, "live", "Labelled", row=ServedRow(shadow, 7, ())
            )
            if e.address == TARGET
            else Resolved(e.address, NS, NS, e.address, "live", e.address, row=ServedRow(NS, 0, ()))
            for k, e in ends.items()
        }
        return found, {}

    monkeypatch.setattr(item_links_read, "resolve", resolve)

    with request_work.collect_served() as served:
        [sample] = (await link_audits.handle_knowledge_links_audit(_input(action="sample"))).samples

    assert sample.to.title == "Labelled"
    assert (shadow, 7) in served.label_sets
    assert NS in served.namespaces


async def test_a_sample_notes_the_item_a_per_item_decision_at_its_end_governs_from(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over the end a links read builds for a per-item decision (`_decision_end`), the
    resolver stood in: fails when an answered sample whose end resolves to a per-item
    decision does not note the item the decision governs from as an item read. The check
    that admitted the decision notes nothing, so the answer's own note is the only one,
    and without it a write drawn from the answer reaches people the item's list does not
    admit."""
    governing = "chat://acme/general/1700000000.000100#source-1"
    decision = DecisionEnd(
        MIRROR,
        "Use the column store",
        "derived",
        shown=NS,
        shown_address=decision_address(NS, "db-choice"),
        access="per_item",
        item=governing,
    )
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.starts = [A]
    world.candidates = [_link(A, sample_id="00000000000000a2")]

    async def resolve(
        scope: Any, ends: Mapping[str, Any], owners: Any = (), **_: Any
    ) -> tuple[dict[str, Resolved], dict[Any, Any]]:
        """The link's `to` end a per-item decision, its owner a document of the namespace."""
        found = {
            k: item_links_read._decision_end(e.address, decision)
            if e.address == TARGET
            else Resolved(e.address, NS, NS, e.address, "live", e.address, row=ServedRow(NS, 0, ()))
            for k, e in ends.items()
        }
        return found, {}

    monkeypatch.setattr(item_links_read, "resolve", resolve)

    with request_work.collect_served() as served:
        [sample] = (await link_audits.handle_knowledge_links_audit(_input(action="sample"))).samples

    assert sample.to.title == "Use the column store"
    assert served.items == {ItemRef(MIRROR, governing)}
    assert NS in served.namespaces


async def test_an_end_stored_where_a_field_class_is_hidden_reads_its_title_masked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a served sample names by its title an end stored in a namespace where a
    field class is hidden from the request, or withholds that end's address, namespace
    or state, the owner's title, the span, or the end's title from the admin alone; or
    when a sample is served while the classes of its ends cannot be read, or such a call
    loses the sample it drew."""
    contract = "Contract of ci@git.example"
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.starts = [A]
    world.candidates = [_link(A, sample_id="00000000000000a1")]

    async def resolve(
        scope: Any, ends: Mapping[str, Any], owners: Any = (), **_: Any
    ) -> tuple[dict[str, Resolved], dict[Any, Any]]:
        """The link's `to` end as stored in `ops`, every other end in the namespace."""
        found = {
            k: Resolved(e.address, "ops", "ops", e.address, "live", title=contract)
            if e.address == TARGET
            else Resolved(e.address, NS, NS, e.address, "live", title=e.address)
            for k, e in ends.items()
        }
        return found, {}

    monkeypatch.setattr(item_links_read, "resolve", resolve)
    # `ops` alone declares a class, so no sample of the namespace is refused.
    parties_world(monkeypatch, [Declaration("ops", "customer", "contact", "facet:board/customer")])
    sample = _input(action="sample")

    async def grants_unread(org: str, namespace: str) -> Any:
        raise ConnectionError("down")

    with monkeypatch.context() as unread:
        unread.setattr(field_access, "held", grants_unread)
        with pytest.raises(field_masking.FieldClassesUnavailable):
            await link_audits.handle_knowledge_links_audit(sample)
    # The draw is stored and nothing of it was shown: the next call answers the sample.
    assert [(r["sample_id"], r["label"]) for r in world.rows.values()] == [
        ("00000000000000a1", "unlabelled")
    ]
    assert world.noted == [] and world.retained == []

    [alone] = (await link_audits.handle_knowledge_links_audit(sample)).samples
    assert (alone.sample_id, alone.to.title) == ("00000000000000a1", contract)
    requests = await requests_with_another_party(
        monkeypatch, "knowledge.links.audit", org=ORG, namespace=NS
    )
    people = [(auth, bound) for auth, bound in requests if not process_caller(auth)]
    assert len(people) >= 2
    for auth, bound in people:
        with acting_as(auth), reach.bound(bound), over_http():
            [shown] = (await link_audits.handle_knowledge_links_audit(sample)).samples
        assert shown.sample_id == alone.sample_id
        assert (shown.owner, shown.span, shown.from_) == (alone.owner, alone.span, alone.from_)
        assert (shown.owner.title, shown.span.text) == ("Login fails", "OPS-7")
        assert (shown.to.title, shown.to.address, shown.to.namespace, shown.to.state) == (
            MASKED,
            TARGET,
            "ops",
            "live",
        )
        assert "ci@git.example" not in shown.to.model_dump_json()


async def test_an_end_is_masked_by_where_it_is_stored_for_the_admin_alone_too_and_only_when_titled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a served sample names by its title an end stored in a mirror whose
    namespace declares a field class hidden from the request, or shows the mirror's name
    for it; when it names an end by its title to the admin alone whose own grants list no
    class where the end is stored, or withholds the owner's title or the span from that
    admin; or when an untitled end stored where a class is hidden reads as masked."""
    contract = "Contract of ci@git.example"
    mirror = "acl-" + "1e" * 12
    eight, nine = "https://tracker.example.com/OPS/8", "https://tracker.example.com/OPS/9"
    world.docs = {
        A: _doc(A, "Login fails", "Blocked by OPS-7."),
        B: _doc(B, "Export stalls", "See OPS-8."),
        C: _doc(C, "Sync lags", "See OPS-9."),
    }
    world.candidates = [
        _link(A, sample_id="00000000000000a1"),
        _link(B, eight, "00000000000000b1"),
        _link(C, nine, "00000000000000c1"),
    ]
    stored = {
        # A copy in a mirror of `legal`, which its node shows.
        TARGET: Resolved(
            TARGET, mirror, "legal", mirror_uri(TARGET, OTHER_MIRRORED_ID), "live", title=contract
        ),
        eight: Resolved(eight, "ops", "ops", eight, "live", title=contract),
        nine: Resolved(nine, "ops", "ops", nine, "live"),
    }

    async def resolve(
        scope: Any, ends: Mapping[str, Any], owners: Any = (), **_: Any
    ) -> tuple[dict[str, Resolved], dict[Any, Any]]:
        """Each link's `to` end as `stored` has it, every other end in the namespace."""
        found = {
            k: stored.get(e.address)
            or Resolved(e.address, NS, NS, e.address, "live", title=e.address)
            for k, e in ends.items()
        }
        return found, {}

    async def owners_of(keys: Any, **_: Any) -> dict[tuple[str, str], str]:
        return {k: "legal" for k in keys if k == (ORG, mirror)}

    async def admin_of_the_source_alone(org: str, namespace: str, role: Role) -> bool:
        return namespace == NS

    def to_ends(answer: Any) -> dict[str, LinkAuditEnd]:
        return {s.owner.address: s.to for s in answer.samples}

    def rest(answer: Any) -> list[tuple[Any, ...]]:
        return [(s.sample_id, s.owner, s.span, s.from_) for s in answer.samples]

    monkeypatch.setattr(item_links_read, "resolve", resolve)
    monkeypatch.setattr(mirrors_store, "owners_of", owners_of)
    # `ops` and `legal` declare a class and the source's namespace none, so no sample of
    # it is refused.
    parties_world(
        monkeypatch,
        [
            Declaration("ops", "customer", "contact", "facet:board/customer"),
            Declaration("legal", "customer", "contact", "facet:contracts/customer"),
        ],
    )
    sample = _input(action="sample", count=3)
    whole = {
        A: LinkAuditEnd(address=TARGET, title=contract, namespace="legal", state="live"),
        B: LinkAuditEnd(address=eight, title=contract, namespace="ops", state="live"),
        C: LinkAuditEnd(address=nine, title="", namespace="ops", state="live"),
    }
    masked = {
        A: whole[A].model_copy(update={"title": MASKED}),
        B: whole[B].model_copy(update={"title": MASKED}),
        C: whole[C],
    }
    alone = await link_audits.handle_knowledge_links_audit(sample)
    assert to_ends(alone) == whole
    assert {s.owner.address: (s.owner.title, s.span and s.span.text) for s in alone.samples} == {
        A: ("Login fails", "OPS-7"),
        B: ("Export stalls", "OPS-8"),
        C: ("Sync lags", "OPS-9"),
    }
    # The admin alone, an admin of the source's namespace only: the grants it holds
    # where the ends are stored list no class.
    with monkeypatch.context() as own:
        own.setattr(authz, "row_reach", admin_of_the_source_alone)
        narrower = await link_audits.handle_knowledge_links_audit(sample)
    assert to_ends(narrower) == masked and rest(narrower) == rest(alone)
    requests = await requests_with_another_party(
        monkeypatch, "knowledge.links.audit", org=ORG, namespace=NS
    )
    people = [(auth, bound) for auth, bound in requests if not process_caller(auth)]
    assert len(people) >= 2
    for auth, bound in people:
        with acting_as(auth), reach.bound(bound), over_http():
            seen = await link_audits.handle_knowledge_links_audit(sample)
        assert to_ends(seen) == masked and rest(seen) == rest(alone)
        assert "ci@git.example" not in seen.model_dump_json()


async def test_the_arms_keep_the_hour_of_the_first_draw(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A draw that moves the arms again keeps the time the first one stored them at, so
    they expire an hour after it however often admins draw: past that hour a draw starts
    from the starts again."""
    owners = [f"https://tracker.example.com/OPS/{100 + i}" for i in range(12)]
    world.docs = {u: _doc(u, "Ticket", "Blocked by OPS-7.") for u in owners}
    world.docs[TARGET] = _doc(TARGET, "Root", "x")
    # Every owner unreadable: each draw moves the arm past the links it examined.
    world.hidden = set(owners)
    world.candidates = [_link(u, sample_id=f"{i:016x}") for i, u in enumerate(owners)]
    world.starts = [owners[0]]
    now = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    async def draw() -> None:
        await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))

    await draw()  # moves the arm past every link, one round of four at a time
    now[0] += 1_800
    await draw()  # finds no link past it: the arm is at the end
    calls = len(world.candidate_calls)
    now[0] += 1_799
    await draw()
    # Still the hour of the first draw: the arm at the end reads nothing.
    assert len(world.candidate_calls) == calls
    now[0] += 2
    await draw()
    assert world.candidate_calls[calls]["arms"] == [Position(owners[0])]


async def test_a_failed_insert_leaves_the_arms_where_they_were(world: World) -> None:
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    world.fail_insert = True
    with pytest.raises(RuntimeError):
        await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    assert link_audits._arms.get((ORG, NS, ASSERTER)) is None

    world.fail_insert = False
    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    # The link the failed draw kept is drawn again, not skipped for the hour.
    assert [s.sample_id for s in answer.samples] == ["00000000000000a1"]


# --- labels -------------------------------------------------------------------------------


async def test_a_label_writes_a_later_version_with_the_caller(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    held = link_audits.ServingIndex((), frozenset(), time.monotonic())
    link_audits._serving.put(ORG, held)
    reads = IndexReads(monkeypatch, [])
    # The read behind the label lands once the answer is in hand.
    landed = asyncio.Event()
    read_labels = store.org_label_counts

    async def label_counts_once_landed(org: str) -> list[dict[str, Any]]:
        await landed.wait()
        return await read_labels(org)

    monkeypatch.setattr(store, "org_label_counts", label_counts_once_landed)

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
    assert (answer.correct, answer.labels, answer.labels_to_promote) == (1, 1, 72)
    assert answer.samples == []
    # The labelling replica's links reads keep the held index while one read behind
    # them takes the serving state again.
    refresh = link_audits._serving_reads.running(ORG)
    assert link_audits._serving.get(ORG) is held and refresh is not None
    landed.set()
    assert await refresh is link_audits._serving.get(ORG) is not held
    assert reads.calls == ["sources", "profiles", "labels"]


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


@pytest.mark.parametrize("how", ["owner", "end"])
async def test_a_label_of_a_sample_the_caller_cannot_read_leaves_the_figures_of_a_missing_one(
    world: World, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when a label of a stored sample whose owner or other end the caller cannot
    read sends what a label of an id no sample has does not: the caller's link scope taken
    for the stored one alone, or the read of the sample, which answers a row for the
    stored id and none for the missing one, and the reads that judge it counted in the
    request, would tell the two apart in `Server-Timing` and the ledger row where the
    answer does not."""
    _counting(world, monkeypatch)
    scope_for = item_links_read.scope_for

    async def counted_scope(org: str, namespace: str, **kw: Any) -> LinkScope:
        _statement(3)  # the read plan's registrations and the label scope's sets
        return await scope_for(org, namespace, **kw)

    monkeypatch.setattr(item_links_read, "scope_for", counted_scope)
    _with_unreadable(world, how, "hidden")
    unread = "00000000000000b1" if how == "owner" else "00000000000000c1"
    label = {"action": "label", "label": "correct"}

    stored = await _figures(world, _input(sample_id=unread, **label))
    missing = await _figures(world, _input(sample_id="0123456789abcdef", **label))

    assert stored.answer == missing.answer == ("NotFoundError", "no such audit sample")
    assert (stored.timing, stored.ledger) == (missing.timing, missing.ledger)
    # The source's read and the link scope.
    assert stored.ledger["out_ch_statements"] == "2"
    assert world.rows[unread]["label"] == "unlabelled"


async def test_an_owner_the_label_scope_leaves_out_is_neither_sampled_nor_labelled(
    world: World,
) -> None:
    """Owners are checked as a links read checks them, on heads carrying their namespace
    and label columns: one whose head carries a removal the caller does not hold is not
    drawn, and its sample, drawn by an admin who held it, answers as a missing one."""
    world.docs = {
        A: _doc(A, "Login fails", "Blocked by OPS-7."),
        B: _doc(B, "Quarterly close", "Blocked by OPS-7."),
        TARGET: _doc(TARGET, "Root", "x"),
    }
    world.removed = {B: ("eng#1:finance",)}
    world.labels = LabelScope(targets=(NS,), unheld={NS: ("eng#1:finance",)})
    withheld = _link(B, sample_id="00000000000000b1")
    world.candidates = [_link(A, sample_id="00000000000000a1"), withheld]
    world.starts = [A, B]

    answer = await link_audits.handle_knowledge_links_audit(_input(action="sample", count=2))

    assert [s.sample_id for s in answer.samples] == ["00000000000000a1"]
    assert "Quarterly close" not in answer.model_dump_json()
    world.rows[withheld["sample_id"]] = _stored(withheld, 4, (0, 5))
    with pytest.raises(NotFoundError, match="no such audit sample"):
        await link_audits.handle_knowledge_links_audit(
            _input(action="label", sample_id="00000000000000b1", label="correct")
        )
    assert world.rows["00000000000000b1"]["label"] == "unlabelled"


async def test_a_label_written_as_its_version_stops_is_retired_and_refused(
    monkeypatch: pytest.MonkeyPatch, world: World
) -> None:
    """An apply that stops the inline version, or a removal of the source, between the
    label's reads and its write retired the version's labels before the label landed:
    the check after the write finds it, retires the label and refuses it, so it never
    counts. An apply that changes something else leaves the label standing, and a shipped
    rule's labels outlive a profile that drops it."""
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    drawn = dict(world.rows["00000000000000a1"])
    IndexReads(monkeypatch, [])
    label = {"action": "label", "sample_id": "00000000000000a1", "label": "correct"}
    narrowed = SourceProfile.model_validate({"extractors": [{**TICKET, "version": 3}]})
    for change in (
        lambda: setattr(world, "profile", StoredProfile(narrowed, version=4)),
        lambda: setattr(world, "source", dataclasses.replace(SRC, source_id=str(uuid.uuid4()))),
    ):
        world.profile, world.source, world.rows["00000000000000a1"] = PROFILE, SRC, dict(drawn)
        world.after_label = change
        link_audits._serving.put(ORG, link_audits.ServingIndex((), frozenset(), time.monotonic()))
        with pytest.raises(PreconditionFailedError) as e:
            await link_audits.handle_knowledge_links_audit(_input(**label))
        assert e.value.to_detail()["reason"] == "extractor_version_not_current"
        retired = world.rows["00000000000000a1"]
        assert (retired["label"], retired["removed"]) == ("correct", 1)
        assert retired["version"] == world.inserted[-2]["version"] + 1
        # Refused, it still reads the serving state again.
        refresh = link_audits._serving_reads.running(ORG)
        assert refresh is not None and await refresh is link_audits._serving.get(ORG)

    world.profile, world.source, world.rows["00000000000000a1"] = PROFILE, SRC, dict(drawn)
    world.after_label = lambda: setattr(world, "profile", StoredProfile(PROFILE.profile, version=4))
    assert (await link_audits.handle_knowledge_links_audit(_input(**label))).correct == 1
    [shipped] = extractor_specs(DEFAULTS.profile.extractors, reference_rules.default_rules())
    world.profile = StoredProfile(SourceProfile.model_validate({"extractors": []}), version=5)
    assert await link_audits._holds_labels(SRC, shipped)


async def test_a_label_of_a_sample_whose_item_changed_is_refused(world: World) -> None:
    """A label judges the text the labeller was shown: once the owner changed, the sample
    is labelled only after a draw cuts it again."""
    world.docs = {A: _doc(A, "Login fails", "Blocked by OPS-7."), TARGET: _doc(TARGET, "Root", "x")}
    world.candidates = [_link(A, sample_id="00000000000000a1")]
    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    world.docs[A] = _doc(A, "Login fails", "Rewritten: still waits on OPS-7.", revision=5)
    label = {"action": "label", "sample_id": "00000000000000a1", "label": "correct"}

    with pytest.raises(PreconditionFailedError) as e:
        await link_audits.handle_knowledge_links_audit(_input(**label))
    assert (e.value.status_code, e.value.to_detail()["reason"]) == (409, "audit_sample_stale")
    assert world.rows["00000000000000a1"]["label"] == "unlabelled"

    await link_audits.handle_knowledge_links_audit(_input(action="sample", count=1))
    labelled = await link_audits.handle_knowledge_links_audit(_input(**label))
    assert labelled.correct == 1


# --- the serving index --------------------------------------------------------------------


PROFILES = {SRC.source_id: PROFILE, OTHER.source_id: DEFAULTS, MIRRORED.source_id: PROFILE}
# The batch profile read, which `IndexReads` replaces.
READ_ORG = source_profile.read_org


class IndexReads:
    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        labels: list[dict[str, Any]],
        *,
        sources: Sequence[KnowledgeSource] = (SRC, OTHER),
        mirror: str = "",
    ) -> None:
        self.calls: list[str] = []
        self.fail = False
        reads = self

        async def index_sources_of(org: str) -> list[KnowledgeSource]:
            reads.calls.append("sources")
            return list(sources)

        async def live_mirrors(org: str, namespaces: Sequence[str]) -> dict[str, str]:
            reads.calls.append("mirrors")
            return {ns: mirror for ns in namespaces} if mirror else {}

        async def read_org(
            org: str, sources: Sequence[KnowledgeSource]
        ) -> dict[str, StoredProfile]:
            reads.calls.append("profiles")
            return {s.source_id: PROFILES[s.source_id] for s in sources}

        async def org_label_counts(org: str) -> list[dict[str, Any]]:
            reads.calls.append("labels")
            if reads.fail:
                raise RuntimeError("store down")
            return labels

        monkeypatch.setattr(sources_store, "index_sources_of", index_sources_of)
        monkeypatch.setattr(mirrors, "live_mirrors", live_mirrors)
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
    link_audits._floor.by_org, link_audits._floor.last = {}, ""
    yield
    link_audits._serving.clear()
    link_audits._failed.clear()
    link_audits._floor.by_org, link_audits._floor.last = {}, ""


async def test_serving_index_reads_sources_profiles_and_labels(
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


class Statements:
    """A client that counts the statements sent to it and answers each with no row."""

    def __init__(self) -> None:
        self.sent = 0

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sent += 1
        return []


async def test_a_miss_reads_profiles_one_statement_a_batch(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """A miss reads the sources and the labels in one statement each, and the profiles in
    one for each `_PROFILE_NAMES` sources: its cost grows with the org's sources, one
    statement past each batch, never one a source."""
    batch = source_rules._PROFILE_NAMES
    many = [
        KnowledgeSource(ORG, f"ns-{i % 5}", f"src-{i:03}", "linear", str(uuid.UUID(int=i + 1)))
        for i in range(2 * batch + 1)
    ]
    reads = IndexReads(monkeypatch, [], sources=many)
    monkeypatch.setattr(source_profile, "read_org", READ_ORG)
    profiles = Statements()
    monkeypatch.setattr(source_rules, "_default_client", lambda: profiles)

    index = await link_audits.serving_index(ORG)

    assert reads.calls == ["sources", "labels"] and profiles.sent == 3
    assert index is not None and index.versions == ()


async def test_an_org_with_no_source_reads_no_label(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """With no active source that holds links the index lists nothing, so its labels go
    unread, and the empty index is kept like any other."""
    reads = IndexReads(monkeypatch, [], sources=())

    index = await link_audits.serving_index(ORG)
    again = await link_audits.serving_index(ORG)

    assert reads.calls == ["sources"] and again is index
    assert index is not None and (index.versions, index.strong) == ((), frozenset())
    assert await link_audits.downgrade_for(ORG, [NS]) == StrongOnly(frozenset())


async def test_a_mirrored_source_is_audited_under_its_mirror(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """A mirrored source's rows name no mirror: the index reads its namespace's live
    mirror, in one more statement, and lists its versions under the mirror its links are
    stored in; in a namespace with no mirror it holds no copy and lists nothing."""
    passing = [_counts(NS, "tickets", "ticket_refs", 2, 73, 0)]
    reads = IndexReads(monkeypatch, passing, sources=(MIRRORED, OTHER), mirror=MIRROR)

    index = await link_audits.serving_index(ORG)

    assert reads.calls == ["sources", "mirrors", "profiles", "labels"]
    assert index is not None and (MIRROR, MIRRORED_ASSERTER) in index.strong
    assert await link_audits.downgrade_for(ORG, [NS, MIRROR]) == StrongOnly(
        frozenset({(MIRROR, MIRRORED_ASSERTER)})
    )
    link_audits._serving.clear()
    IndexReads(monkeypatch, [], sources=(MIRRORED,), mirror=MIRROR)
    [due] = await link_audits.due_versions(ORG, NS)
    assert (due.audited.ref, due.audited.owner_namespace, due.state) == (
        "tickets/ticket_refs@2",
        MIRROR,
        "undecided",
    )
    link_audits._serving.clear()
    IndexReads(monkeypatch, [], sources=(MIRRORED,))
    assert await link_audits.due_versions(ORG, NS) == []


async def test_callers_that_miss_the_index_at_once_share_one_read(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    reads = IndexReads(monkeypatch, [])
    first, second = await asyncio.gather(
        link_audits.serving_index(ORG), link_audits.serving_index(ORG)
    )
    assert first is second and reads.calls == ["sources", "profiles", "labels"]


async def test_a_due_index_answers_while_one_read_replaces_it_behind(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """Half its life old, an org's index still answers every links read at once while one
    read behind them replaces it; past its life, a read waits on its own read."""
    reads = IndexReads(monkeypatch, [])
    now = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    held = await link_audits.serving_index(ORG)
    now[0] += link_audits.SERVING_REFRESH_S

    due = await link_audits.serving_index(ORG)
    again = await link_audits.serving_index(ORG)
    refresh = link_audits._serving_reads.running(ORG)

    assert due is held and again is held and refresh is not None
    replaced = await refresh
    assert await link_audits.serving_index(ORG) is replaced is not held
    assert reads.calls == ["sources", "profiles", "labels"] * 2
    now[0] += link_audits.SERVING_LIFE_S
    assert await link_audits.serving_index(ORG) is not replaced
    assert len(reads.calls) == 9


async def test_a_read_behind_its_callers_is_charged_to_the_org_in_a_context_of_its_own(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """Fails when the read that replaces a due index runs under the quota key, the tenant
    key, the token or the request (and so the deadline) of the caller that found it due,
    not charged to the org in a context of its own."""
    reads = IndexReads(monkeypatch, [])
    now = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    held = await link_audits.serving_index(ORG)
    now[0] += link_audits.SERVING_REFRESH_S
    sources_of = sources_store.index_sources_of  # the read `IndexReads` answers
    seen: list[tuple[str, str, Any, Any]] = []

    async def watched(org: str) -> list[KnowledgeSource]:
        seen.append(
            (quota_key_var.get(), tenant_pool.current_key(), current_auth(), request_work.current())
        )
        return await sources_of(org)

    monkeypatch.setattr(sources_store, "index_sources_of", watched)

    async def caller() -> asyncio.Future[Any] | None:
        """The read behind a caller with a quota key, a token and a request of its own."""
        set_quota_key(f"{ORG}:{PERSON.subject}")
        request_work.begin()
        with acting_as(PERSON):
            assert await link_audits.serving_index(ORG) is held
        return link_audits._serving_reads.running(ORG)

    refresh = await asyncio.create_task(caller())  # the caller's context ends with its task
    assert refresh is not None
    await refresh

    assert seen == [(org_quota_key(ORG), ORG, None, None)]
    assert reads.calls == ["sources", "profiles", "labels"] * 2


async def _links_read() -> Any:
    return await link_audits.downgrade_for(ORG, [NS])


async def _source_list() -> Any:
    entry = KnowledgeSourceEntry.model_construct(
        name="tickets",
        extractors=[
            SourceExtractor(id="ticket_refs", version=2, origin="deployment", matched=3, linked=3)
        ],
    )
    await link_audits.fill_serving(ORG, NS, [entry])
    return entry.model_dump()


async def _worklist() -> Any:
    return [(d.audited.ref, d.state, d.label) for d in await link_audits.due_versions(ORG, NS)]


@pytest.mark.parametrize(
    "caller", [_links_read, _source_list, _worklist], ids=["links", "source_list", "worklist"]
)
async def test_the_first_read_of_an_org_s_index_counts_in_no_caller_s_request(
    monkeypatch: pytest.MonkeyPatch, fresh: None, caller: Callable[[], Awaitable[Any]]
) -> None:
    """Fails when the read of an org's index that the first caller to miss it waits on
    counts in that caller's request: it reads every source, profile and sample of the org,
    another namespace's too, so a links read, a source list or a worklist in one namespace
    would carry in its `Server-Timing` `ch` part and its ledger row's statement figures
    the samples another namespace holds, which its answer does not. The read is charged to
    the org, its quota key and its tenant key, in a context of its own, as the read behind
    a due index is."""
    own = [_counts(NS, "tickets", "ticket_refs", 2, 50, 0)]
    elsewhere = [_counts("ops", "board", "closing_references", 1, 51, 9)]
    seen: list[tuple[str, str, Any, Any]] = []

    async def first_call(labels: list[dict[str, Any]]) -> _Figures:
        """`caller` as the first of the org, in a request of a person of its own that
        sends one statement besides, each of the index's reads noting one statement of
        the request it runs in, of as many rows as it reads."""
        link_audits._serving.clear()
        IndexReads(monkeypatch, labels)
        sources_of, read_org = sources_store.index_sources_of, source_profile.read_org
        label_counts = store.org_label_counts

        async def counted_sources(org: str) -> list[KnowledgeSource]:
            found = await sources_of(org)
            _statement(len(found))
            return found

        async def counted_profiles(
            org: str, sources: Sequence[KnowledgeSource]
        ) -> dict[str, StoredProfile]:
            _statement(len(sources))
            return await read_org(org, sources)

        async def counted_labels(org: str) -> list[dict[str, Any]]:
            key = tenant_pool.current_key()
            seen.append((quota_key_var.get(), key, current_auth(), request_work.current()))
            rows = await label_counts(org)
            _statement(sum(int(r["correct"]) + int(r["incorrect"]) for r in rows))
            return rows

        monkeypatch.setattr(sources_store, "index_sources_of", counted_sources)
        monkeypatch.setattr(source_profile, "read_org", counted_profiles)
        monkeypatch.setattr(store, "org_label_counts", counted_labels)
        with request_work.http_owner({}):
            bag = request_work.begin()
            set_quota_key(f"{ORG}:{PERSON.subject}")
            tenant_pool.set_key(ORG)
            _statement(1)
            with acting_as(PERSON):
                answer = await caller()
            return _Figures(
                answer, server_timing_header(9, 8, narrowed=False), request_work_columns(bag)
            )

    # Each call's context ends with its task.
    alone = await asyncio.create_task(first_call(own))
    beside = await asyncio.create_task(first_call(own + elsewhere))

    assert beside.answer == alone.answer
    assert (beside.timing, beside.ledger) == (alone.timing, alone.ledger)
    # The caller's own statement alone.
    assert beside.ledger["out_ch_statements"] == "1"
    assert seen == [(org_quota_key(ORG), ORG, None, None)] * 2


def _waiting(
    monkeypatch: pytest.MonkeyPatch, *, fails: bool = False
) -> tuple[asyncio.Event, IndexReads]:
    """Index reads, recorded, whose label read waits for the event answered, then answers
    no label, or raises when `fails`."""
    reads = IndexReads(monkeypatch, [])
    gate = asyncio.Event()

    async def org_label_counts(org: str) -> list[dict[str, Any]]:
        reads.calls.append("labels")
        await gate.wait()
        if fails:
            raise RuntimeError("store down")
        return []

    monkeypatch.setattr(store, "org_label_counts", org_label_counts)
    return gate, reads


async def _both_waiting() -> tuple[asyncio.Future[Any], asyncio.Future[Any]]:
    """A links read that misses the index and starts its read, then a worklist that joins
    that read, both waiting on it."""
    missed = asyncio.ensure_future(link_audits.downgrade_for(ORG, [NS]))
    for _ in range(5):
        await asyncio.sleep(0)
    assert link_audits._serving_reads.running(ORG) is not None
    joined = asyncio.ensure_future(link_audits.due_versions(ORG, NS))
    for _ in range(5):
        await asyncio.sleep(0)
    return missed, joined


@pytest.mark.parametrize("stops", ["missed", "joined"])
async def test_a_caller_that_stops_waiting_leaves_the_read_to_the_others(
    monkeypatch: pytest.MonkeyPatch, fresh: None, stops: str
) -> None:
    """Fails when a caller that stops waiting on the index's read, as a request past its
    deadline does, cancels the read for the callers that wait with it: whether the links
    read that started it or the worklist that joined it stops, the other takes the index
    of the one read, and the index is stored."""
    gate, reads = _waiting(monkeypatch)
    missed, joined = await _both_waiting()

    (missed if stops == "missed" else joined).cancel()
    await asyncio.sleep(0)
    gate.set()

    if stops == "missed":
        [due] = await joined
        assert due.audited.ref == "tickets/ticket_refs@2" and missed.cancelled()
    else:
        assert await missed == StrongOnly(frozenset()) and joined.cancelled()
    assert link_audits._serving.get(ORG) is not None
    # One read, labels once: the worklist joined the running read.
    assert reads.calls == ["sources", "profiles", "labels"]


async def test_a_failed_read_reaches_every_caller_that_waits_on_it(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """Fails when the error of the index's read reaches only the caller that started it:
    the links read that missed the index serves every extractor row as a lead and says
    so, the worklist that joined its read raises it, and nothing is stored: one read, whose
    labels both waited on."""
    gate, reads = _waiting(monkeypatch, fails=True)
    degradations.begin()
    missed, joined = await _both_waiting()

    gate.set()

    assert await missed is EVERY_EXTRACTOR
    with pytest.raises(RuntimeError, match="store down"):
        await joined
    assert degradations.current() == ["knowledge: extractor_links_lead (serving_unread)"]
    assert link_audits._serving.get(ORG) is None
    # One read, labels once: the worklist joined the running read.
    assert reads.calls == ["sources", "profiles", "labels"]


async def test_a_label_does_not_take_an_index_read_begun_before_it(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """A read of the index runs, its labels read, when a label reads it again: the read
    the label starts, which holds it, is the one kept and served, and the earlier read's
    answer, ending after it, is not stored over it."""
    labels: list[dict[str, Any]] = []
    IndexReads(monkeypatch, labels)
    reading, gate = asyncio.Event(), asyncio.Event()
    calls = 0

    async def org_label_counts(org: str) -> list[dict[str, Any]]:
        nonlocal calls
        calls += 1
        seen = list(labels)
        if calls == 1:
            reading.set()
            await gate.wait()
        return seen

    monkeypatch.setattr(store, "org_label_counts", org_label_counts)
    before = asyncio.ensure_future(link_audits.serving_index(ORG))
    await reading.wait()

    labels.append(_counts(NS, "tickets", "ticket_refs", 2, 73, 0))
    link_audits._relabelled(ORG)
    refresh = link_audits._serving_reads.running(ORG)
    assert refresh is not None
    after = await asyncio.wait_for(refresh, 5)
    gate.set()
    earlier = await before

    assert (NS, ASSERTER) in after.strong and (NS, ASSERTER) not in earlier.strong
    assert link_audits._serving.get(ORG) is after and calls == 2
    assert await link_audits.serving_index(ORG) is after


async def test_a_label_leaves_another_orgs_index_read_to_land(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """A label in one org touches no other org's index: a read of another org's index
    running across the label is stored, so that org's next links read takes it."""
    IndexReads(monkeypatch, [])
    reading, gate = asyncio.Event(), asyncio.Event()

    async def org_label_counts(org: str) -> list[dict[str, Any]]:
        if org == "beta":
            reading.set()
            await gate.wait()
        return []

    monkeypatch.setattr(store, "org_label_counts", org_label_counts)
    held = link_audits.ServingIndex((), frozenset(), time.monotonic())
    link_audits._serving.put(ORG, held)
    other = asyncio.ensure_future(link_audits.serving_index("beta"))
    await reading.wait()

    link_audits._relabelled(ORG)
    refresh = link_audits._serving_reads.running(ORG)
    assert refresh is not None and link_audits._serving.get(ORG) is held
    await refresh
    gate.set()
    stored = await other

    assert stored is not None and link_audits._serving.get("beta") is stored


async def test_serving_index_unreadable_fails_closed(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    reads = IndexReads(monkeypatch, [])
    reads.fail = True
    degradations.begin()
    assert await link_audits.serving_index(ORG) is None
    assert await link_audits.downgrade_for(ORG, [NS]) is EVERY_EXTRACTOR
    # The answer says why its extractor links are leads.
    assert degradations.current() == ["knowledge: extractor_links_lead (serving_unread)"]


async def test_downgrade_binds_the_strong_pairs_in_reach(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    IndexReads(monkeypatch, [_counts(NS, "tickets", "ticket_refs", 2, 73, 0)])
    assert await link_audits.downgrade_for(ORG, [NS]) == StrongOnly(frozenset({(NS, ASSERTER)}))
    # A fresh inline extractor serves leads: no pair of its namespace is bound.
    link_audits._serving.clear()
    IndexReads(monkeypatch, [])
    assert await link_audits.downgrade_for(ORG, [NS]) == StrongOnly(frozenset())


def _mirrored_pair(i: int) -> tuple[str, str]:
    """A strong pair as a mirrored source's shipped extractor names it, by the source's id."""
    return ("platform-eng", f"extractor:11111111-2222-4333-8444-{i:012x}/closing_references@1")


async def test_downgrade_binds_what_one_parameter_carries(fresh: None) -> None:
    """The strong pairs in reach are bound while the links read's one parameter carries
    them as the driver renders them; one pair more and every extractor link of the read
    is a lead, which its answer says."""
    degradations.begin()
    pairs: list[tuple[str, str]] = []
    size = 2
    while size + ch_params.rendered_width(_mirrored_pair(len(pairs))) <= ch_params.FIELD_BYTES:
        size += ch_params.rendered_width(_mirrored_pair(len(pairs)))
        pairs.append(_mirrored_pair(len(pairs)))
    link_audits._serving.put(ORG, link_audits.ServingIndex((), frozenset(pairs), time.monotonic()))

    down = await link_audits.downgrade_for(ORG, ["platform-eng"])

    assert isinstance(down, StrongOnly) and len(down.pairs) == len(pairs)
    terms = item_links_read.authority_terms(SimpleNamespace(downgraded=down), "strong")  # type: ignore[arg-type]
    bound = terms.params["strong"]
    assert ch_params.fits(bound)
    assert not ch_params.fits([*bound, _mirrored_pair(len(pairs))])
    assert degradations.current() == []
    # Strong pairs of a namespace the reader does not read are not bound.
    assert await link_audits.downgrade_for(ORG, [NS]) == StrongOnly(frozenset())

    link_audits._serving.put(
        ORG,
        link_audits.ServingIndex(
            (), frozenset([*pairs, _mirrored_pair(len(pairs))]), time.monotonic()
        ),
    )
    assert await link_audits.downgrade_for(ORG, ["platform-eng"]) is EVERY_EXTRACTOR
    assert degradations.current() == ["knowledge: extractor_links_lead (serving_over_bound)"]


async def test_a_below_floor_default_is_due_and_counted(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    IndexReads(monkeypatch, [_counts("ops", "board", "closing_references", 1, 51, 9)])
    due = {d.audited.ref: (d.state, d.label) for d in await link_audits.due_versions(ORG, "ops")}
    assert due == {
        "board/closing_references@1": (
            "below_floor",
            "board: closing_references v1: below the floor; label more samples, or change the "
            "rule and apply a new version",
        )
    }
    [fresh_inline] = await link_audits.due_versions(ORG, NS)
    assert (fresh_inline.state, fresh_inline.label) == (
        "undecided",
        "tickets: ticket_refs v2: undecided; label samples to decide it",
    )

    async def labelled_orgs() -> list[str]:
        return [ORG]

    monkeypatch.setattr(store, "labelled_orgs", labelled_orgs)
    # A count that reached no labelled org yet, as after a restart, answers none, not 0.
    assert await link_audits.below_floor_count(stop_at=time.monotonic()) is None
    assert await link_audits.below_floor_count(stop_at=time.monotonic() + 60) == 1
    # A count the deadline cuts short counts the org as the last count that read it.
    assert await link_audits.below_floor_count(stop_at=time.monotonic()) == 1


async def test_a_floor_count_cut_short_goes_on_at_the_next(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """Each count's deadline lets it read one org: the counts read the orgs in turn, each
    counting the orgs it did not reach as the last count that read them did, so every
    org is counted; none is answered until every org was read once, since a sum without
    an unread org could read 0 where versions are below the floor. An org with no label
    left drops out."""
    below = {"acme": 1, "beta": 2, "gamma": 0}
    orgs = sorted(below)
    read: list[str] = []
    clock = ManualClock()  # the module's clock alone: the event loop's keeps running

    async def labelled_orgs() -> list[str]:
        return list(orgs)

    async def read_index(org: str) -> Any:
        read.append(org)
        clock.advance(1)
        version = SimpleNamespace(serving=SimpleNamespace(verdict=Verdict.BELOW_FLOOR))
        return SimpleNamespace(versions=[version] * below[org])

    monkeypatch.setattr(store, "labelled_orgs", labelled_orgs)
    monkeypatch.setattr(link_audits, "read_index", read_index)
    monkeypatch.setattr(link_audits, "time", clock)

    counts = [await link_audits.below_floor_count(stop_at=clock.t + 1) for _ in range(4)]

    assert read == ["acme", "beta", "gamma", "acme"] and counts == [None, None, 3, 3]
    orgs.remove("beta")
    assert await link_audits.below_floor_count(stop_at=clock.t + 1) == 1
    assert read[-1] == "gamma"


async def test_a_due_entry_waits_since_its_profile_was_applied(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """A lead-serving version's worklist entry waits since its source's profile was last
    applied, the profile row's version the index read with the profile: no further read.
    A source with no profile row waits since it was added."""
    applied = datetime(2026, 12, 1, 9, 30)
    stamped = dataclasses.replace(
        PROFILE, row_version=int(applied.replace(tzinfo=UTC).timestamp()) * 10**9
    )
    monkeypatch.setitem(PROFILES, SRC.source_id, stamped)
    reads = IndexReads(monkeypatch, [])

    _, _, [entry] = await knowledge_worklist.extractors_due(ORG, NS, 10, None)  # type: ignore[arg-type]

    assert (entry.ref, entry.waiting_since) == ("tickets/ticket_refs@2", applied)
    assert reads.calls == ["sources", "profiles", "labels"]


async def test_a_version_no_label_can_promote_says_so(
    monkeypatch: pytest.MonkeyPatch, fresh: None
) -> None:
    """At a floor of 1.0 no number of correct labels passes a version: one with too few
    labels is named so, not as below the floor."""
    IndexReads(monkeypatch, [])
    monkeypatch.setattr(settings, "knowledge_extractor_precision_floor", 1.0)
    [due] = await link_audits.due_versions(ORG, NS)
    assert (due.state, due.label) == (
        "undecided",
        "tickets: ticket_refs v2: no number of correct labels promotes it at this floor",
    )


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
    assert (current.serving, earlier.serving) == ("lead", None)


@pytest.mark.parametrize("minimum", [50, 2])
async def test_the_source_list_and_the_worklist_move_with_no_hidden_label(
    monkeypatch: pytest.MonkeyPatch, fresh: None, minimum: int
) -> None:
    """Fails when the source list or the worklist answers a count of the version's labels,
    which a namespace admin is listed whatever samples it may read: one label of a sample
    it cannot read, beside the 49 it reads (or one, at two labels), would move the source
    list's labels, lower bound and labels to promote, the worklist's labels to promote, and
    whether its state reads too few labels. Both answer the version's serving state and
    verdict alone, the same with or without the hidden label, while a label of the caller's
    own would leave both as they are too."""
    monkeypatch.setattr(settings, "knowledge_extractor_audit_min_labels", minimum)
    readable = 49 if minimum == 50 else 1

    async def listed(labels: int) -> tuple[Any, Any]:
        link_audits._serving.clear()
        IndexReads(monkeypatch, [_counts(NS, "tickets", "ticket_refs", 2, labels, 0)])
        return await _source_list(), await _worklist()

    without, hidden = await listed(readable), await listed(readable + 1)

    assert hidden == without
    [extractor] = without[0]["extractors"]
    assert extractor["serving"] == "lead"
    assert not {"labels", "lower_bound", "labels_to_promote"} & extractor.keys()
    [(ref, state, label)] = without[1]
    assert (ref, state) == ("tickets/ticket_refs@2", "undecided")
    assert label == "tickets: ticket_refs v2: undecided; label samples to decide it"
