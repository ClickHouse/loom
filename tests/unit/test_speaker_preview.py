"""`erasure.speaker_preview` over fakes of the knowledge, hold, decision and auth reads:
who may preview which namespaces, what is listed, what could not be checked, and what
the audit row keeps. CH-free."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

import pytest
from loom.erasure import speaker_request_from_preview
from pydantic import ValidationError as PydanticValidationError

from server.auth import authz, reach, sharing
from server.auth import context as auth_context
from server.auth.jwt import AuthInfo
from server.code.app import person_rows
from server.core import grant_cache, instances, keyed_hash, label_scope, request_work
from server.core.errors import (
    AuthInsufficientError,
    HoldsUnreadableError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.field_classes import Declaration
from server.core.label_scope import ItemRef, LabelScope
from server.core.per_item_scope import Rows
from server.core.principals import COLLECTION_PREFIX
from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput
from server.erasure.app import speaker_preview as sp
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.per_item_rows import PERSON_PER_ITEM_MIGRATION
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import derived_rows, outside_rows, speaker_items
from server.knowledge.app import field_masking, legal_holds, person_directory, source_retirements
from server.knowledge.app import mirrors as app_mirrors
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.discussion import Kind, Participant, Turn, TurnMap
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.speaker_text import paragraph_turn_map
from server.knowledge.store.documents import DocumentRow
from server.memory.app import entity_key, speaker_decisions
from server.memory.app import labels as label_state
from server.memory.app.speaker_decisions import FoundDecision
from server.memory.domain.decision_verdicts import Judged
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.operations.base import Role
from server.settings import settings
from tests.unit._field_class_world import parties_world, requests_with_another_party
from tests.unit.principals import acting_as, principal

ORG = "acme"
NOW = datetime(2026, 12, 1, tzinfo=UTC)
JUDGE_KEYS = speaker_decisions.judge_keys  # the real one, which a test puts back
RESERVED = "acl-0123456789abcdef01234567"
MIRROR = "acl-0123456789abcdef0123abcd"


def _auth(role: Role) -> AuthInfo:
    return AuthInfo(
        subject="dana", org=ORG, namespaces=("*",), roles=(role,), is_service_account=False
    )


NS_ADMIN = _auth(Role.ADMIN)
ORG_ADMIN = _auth(Role.ORG_ADMIN)
PLATFORM_ADMIN = AuthInfo(
    subject="root",
    org="other",
    namespaces=("*",),
    roles=(Role.PLATFORM_ADMIN,),
    is_service_account=False,
)


@dataclass
class Doc:
    """One stored discussion document of the fake world."""

    ns: str
    uri: str
    title: str
    participants: list[tuple[str, str, str]]
    turns: list[tuple[str, int, str]]
    kind: Kind = "meeting"
    revision: int = 1
    deleted: bool = False
    sources: tuple[str, ...] = ("Weekly",)
    mapped: bool = True  # False: no turn map row, read back from its paragraphs
    older_sources: tuple[str, ...] = ()  # an older version's tags, which the head dropped
    item_type: str = ""  # '' for the kind's own: a chat thread or a meeting transcript
    people: tuple[Participant, ...] = ()  # given: the participants instead of `participants`

    def item(self) -> str:
        return self.item_type or ("slack_thread" if self.kind == "chat" else "meeting_transcript")

    def text(self) -> str:
        return "\n\n".join(f"{s}: {w}" for s, _r, w in self.turns)

    def turn_map(self) -> TurnMap:
        text, at, turns = self.text(), 0, []
        for i, (speaker, ref, words) in enumerate(self.turns):
            body = f"{speaker}: {words}"
            start = text.index(body, at)
            at = start + len(body)
            turns.append(Turn(i + 1, speaker, ref, None, None, None, start, at, "", None))
        return TurnMap(
            kind=self.kind,
            item_type=self.item(),
            item_time=NOW,
            time_precision="turn",
            recording_start=None,
            recording_link="",
            topic="",
            participants=self.people
            or tuple(Participant(n, e, s) for n, e, s in self.participants),
            turns=tuple(turns),
            low_confidence=(),
            confidence_available=False,
        )

    def keys(self) -> tuple[str, ...]:
        return self.turn_map().speaker_keys() if self.mapped else ()

    def row(self) -> DocumentRow:
        item = self.item()
        return DocumentRow(
            org=ORG,
            namespace=self.ns,
            source_uri=self.uri,
            doc_id=self.uri,
            title=self.title,
            content=self.text(),
            tags=[f"source:{s}" for s in self.sources],
            metadata=json.dumps(
                {
                    **(
                        {"source_kind": "slack"}
                        if self.kind == "chat"
                        else {"ingested_format": "transcript"}
                    ),
                    "source_item_type": item,
                    "source_modified_at": NOW.isoformat(),
                }
            ),
            version=self.revision,
            revision=self.revision,
            superseded_at=NOW if self.deleted else None,
            ingested_at=NOW,
        )

    def loaded(self) -> docs.LoadedDoc:
        turn_map = self.turn_map() if self.mapped else paragraph_turn_map(self.text())
        assert turn_map is not None
        return docs.LoadedDoc(
            source_uri=self.uri,
            row=self.row(),
            text=self.text(),
            turn_map=turn_map,
            tags=tuple(f"source:{s}" for s in self.sources),
            source_names=frozenset(self.sources),
            source_name=self.sources[0] if self.sources else "",
            item_type=json.loads(self.row().metadata)["source_item_type"],
            item_time=NOW,
        )


@dataclass
class World:
    """The fake stores and gates one test sets up."""

    docs: list[Doc] = field(default_factory=list)
    admin_of: set[str] = field(default_factory=lambda: {"eng"})
    hidden: list[str] = field(default_factory=list)
    readable: list[str] = field(default_factory=list)
    discussion: list[str] = field(default_factory=lambda: ["eng"])
    counts: dict[str, dict[str, dict[str, int]]] = field(default_factory=dict)
    titles: dict[str, list[docs.TitleHit]] = field(default_factory=dict)
    holds: dict[str, HeldSet] = field(default_factory=dict)
    holds_fail: bool = False
    tags_fail: bool = False
    decisions: list[FoundDecision] = field(default_factory=list)
    # A decision's judgement over its versions by its memory key; otherwise its pages' own.
    judged: dict[str, Judged] = field(default_factory=dict)
    sources: docs.SpeakerSources = field(
        default_factory=lambda: docs.SpeakerSources(ORG, (), {}, frozenset())
    )
    slack: docs.SlackResolution = field(default_factory=lambda: docs.SlackResolution({}))
    owed: dict[str, list[docs.OwedHead]] = field(default_factory=dict)
    owed_too_many: set[str] = field(default_factory=set)
    labels: list[docs.LabelCount] = field(default_factory=list)
    reads: list[tuple[str, str]] = field(default_factory=list)
    # S0's view and limit, as each call bound them
    s0: list[tuple[str, dict[str, Any], int]] = field(default_factory=list)
    # The preview record: (preview id, kind, namespace, key) -> value
    record: dict[tuple[str, str, str, str], str] = field(default_factory=dict)
    hidden_asked: int = 0
    active: int = 0
    most_active: int = 0
    # S8's rows and the namespaces past its bound; a chat workspace's names pass by its
    # drawer's name; the chat workspaces that answered; the names each workspace was asked
    # and by when; each repository namespace's repository, and each whose history is read
    # elsewhere with where from; the namespaces the change-history read was bound to, and
    # the change-history rows by login as stored: ns -> [(login, row)]
    stored: list[docs.StoredId] = field(default_factory=list)
    stored_cut: set[str] = field(default_factory=set)
    # S10's rows: chat member ids by email, and other upstream ids; the namespaces past
    # its bound, and the person keys -> email each read bound; an unloadable entity hash key
    identified: list[docs.StoredId] = field(default_factory=list)
    identified_upstream: list[docs.IdentifiedId] = field(default_factory=list)
    identified_cut: set[str] = field(default_factory=set)
    identified_keys: list[dict[str, str]] = field(default_factory=list)
    key_unavailable: bool = False
    directory: dict[str, person_directory.MemberNames | Exception] = field(default_factory=dict)
    # What the user directories of the served sources answer, and the (source names,
    # emails, deadline) each lookup asked
    accounts: person_directory.Directory = field(default_factory=person_directory.Directory)
    accounts_asked: list[tuple[list[str], list[str], float]] = field(default_factory=list)
    spaces: list[docs.SlackSpace] = field(default_factory=list)
    names_asked: list[tuple[str, list[str]]] = field(default_factory=list)
    names_by: list[float] = field(default_factory=list)
    repositories: dict[str, str] = field(default_factory=dict)
    elsewhere: dict[str, tuple[str, str]] = field(default_factory=dict)
    code_namespaces_asked: list[list[str]] = field(default_factory=list)
    code_rows: dict[str, list[tuple[str, dict[str, Any]]]] = field(default_factory=dict)
    # The rows earlier erasures left outside their reach, by namespace, and the
    # (namespaces, person hashes) each count was asked for
    outside: dict[str, list[outside_rows.Listed]] = field(default_factory=dict)
    outside_asked: list[tuple[list[str] | None, list[str]]] = field(default_factory=list)
    # Whether every live process runs a migration, and each one asked
    fleet_ready: bool = True
    fleet_asked: list[int] = field(default_factory=list)
    # (namespace, origin) -> store id -> the keys of the record a source's identity stream
    # keyed by it; each read as (namespace, origin, store ids); a failing read
    linked: dict[tuple[str, str], dict[str, tuple[str, ...]]] = field(default_factory=dict)
    linked_asked: list[tuple[str, str, list[str]]] = field(default_factory=list)
    linked_fail: bool = False
    # namespace -> the decision keys a stored record of which holds the person's keys; the
    # person keys each people-field read and each judgement took
    holding: dict[str, list[Any]] = field(default_factory=dict)
    keys_read: list[frozenset[str]] = field(default_factory=list)

    def live(self, ns: str) -> list[Doc]:
        return [d for d in self.docs if d.ns == ns and not d.deleted]

    def gone(self, ns: str) -> list[Doc]:
        return [d for d in self.docs if d.ns == ns and d.deleted]


def _ids(**kw: Any) -> dict[str, Any]:
    return {"emails": [], "slack_user_ids": [], "speaker_names": [], **kw}


def _input(namespaces: list[str] | None = None, **kw: Any) -> ErasureSpeakerPreviewInput:
    ids = kw.pop("identifiers", None) or _ids(emails=["ana@acme.com"])
    return ErasureSpeakerPreviewInput(
        org=ORG, namespaces=namespaces or ["eng"], identifiers=ids, **kw
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return install_world(monkeypatch)


def install_world(monkeypatch: pytest.MonkeyPatch) -> World:
    """A World in place of every read and gate the preview makes."""
    w = World()

    async def row_in_scope(org: str, ns: str, role: Role = Role.VIEWER, **_: Any) -> bool:
        return ns in w.admin_of

    async def hidden_from(org: str) -> list[str]:
        w.hidden_asked += 1
        return list(w.hidden)

    async def readable(auth: Any, org: str) -> list[str]:
        return list(w.readable)

    async def every_namespace_scope(org: str) -> auth_context.OrgScopeFilter:
        hidden = list(w.hidden)
        return auth_context.OrgScopeFilter(
            accessible=True,
            where=" AND NOT has({ns_hidden:Array(String)}, namespace)",
            params={"ns_hidden": hidden},
            hidden=tuple(hidden),
        )

    async def discussion_namespaces(
        org: str, *, limit: int, where: str = "", params: Any = None
    ) -> list[str]:
        # The store's S0 leaves reserved names out (`not_reserved_sql`), and binds the
        # caller's view; so does the fake.
        w.reads.append(("S0", ""))
        w.s0.append((where, dict(params or {}), limit))
        hidden = set((params or {}).get("ns_hidden") or ())
        found = [ns for ns in w.discussion if not ns.startswith("acl-") and ns not in hidden]
        return sorted(found)[:limit]

    async def write_preview(org: str, preview_id: str, rows: Any, **_: Any) -> None:
        for kind, ns, key, value in rows:
            w.reads.append(("write", kind))
            w.record[(preview_id, kind, ns, key)] = value

    def matches(d: Doc, keys: list[str]) -> bool:
        return bool(set(d.keys()) & set(keys))

    async def namespaces_matching(org: str, namespaces: Any, keys: Any, *, limit: int) -> list[str]:
        w.reads.append(("S1m", ""))
        return sorted({d.ns for d in w.docs if d.ns in namespaces and matches(d, list(keys))})[
            :limit
        ]

    async def unchecked_counts_org(org: str, namespaces: Any) -> dict[str, Any]:
        return {ns: c for ns, c in w.counts.items() if ns in namespaces}

    async def titles_naming_org(
        org: str, namespaces: Any, needles: Any, *, limit_by: int
    ) -> dict[str, Any]:
        return {ns: hits for ns, hits in w.titles.items() if ns in namespaces}

    async def titles_naming(org: str, ns: str, needles: Any, *, limit: int) -> list[docs.TitleHit]:
        return []

    async def sources_of(org: str, namespaces: Any) -> docs.SpeakerSources:
        return w.sources

    async def resolve_slack_org(srcs: Any, emails: Any, **_: Any) -> docs.SlackResolution:
        return replace(w.slack, spaces=tuple(w.spaces)) if w.spaces else w.slack

    async def owed_heads(org: str, ns: str) -> list[docs.OwedHead]:
        if ns in w.owed_too_many:
            raise docs.OwedHeadsTooMany(ns)
        return w.owed.get(ns, [])

    async def candidate_uris(org: str, ns: str, keys: Any, *, limit: int) -> list[str]:
        w.reads.append(("S1", ns))
        return sorted(d.uri for d in w.live(ns) if matches(d, list(keys)))[:limit]

    async def deleted_candidate_uris(org: str, ns: str, keys: Any, *, limit: int) -> list[str]:
        w.reads.append(("S1d", ns))
        return sorted(d.uri for d in w.gone(ns) if matches(d, list(keys)))[:limit]

    async def candidate_count(org: str, ns: str, keys: Any, *, deleted: bool) -> int:
        w.reads.append(("S1c", ns))
        return sum(1 for d in (w.gone(ns) if deleted else w.live(ns)) if matches(d, list(keys)))

    async def pending_uris(org: str, ns: str, *, limit: int) -> list[Any]:
        w.reads.append(("S2", ns))
        return [
            docs.Pending(d.uri, d.revision, d.deleted)
            for d in w.docs
            if d.ns == ns and not d.mapped
        ][:limit]

    async def load_current(org: str, ns: str, uris: Any) -> dict[str, docs.LoadedDoc]:
        w.reads.append(("page", ns))
        w.active += 1
        w.most_active = max(w.most_active, w.active)
        await asyncio.sleep(0)
        w.active -= 1
        return {d.uri: d.loaded() for d in w.live(ns) if d.uri in uris}

    async def load_deleted(org: str, ns: str, uris: Any) -> dict[str, docs.LoadedDoc]:
        w.reads.append(("page", ns))
        return {d.uri: d.loaded() for d in w.gone(ns) if d.uri in uris}

    async def heads_of(org: str, ns: str, uris: Any) -> dict[str, docs.HeadLabel]:
        return {
            d.uri: docs.HeadLabel(d.title, d.revision, NOW, d.deleted)
            for d in w.docs
            if d.ns == ns and d.uri in uris
        }

    async def top_labels(
        org: str, ns: str, *, source_names: Any, per_source: int
    ) -> dict[str, set[str]]:
        w.reads.append(("S4t", ns))
        out: dict[str, set[str]] = {}
        for r in w.labels:
            if (name := r.source_tag.removeprefix("source:")) in source_names:
                out.setdefault(r.label, set()).add(name)
        return out

    async def label_counts(org: str, ns: str, labels: Any) -> list[Any]:
        return [r for r in w.labels if r.label in labels]

    async def held_set(org: str, ns: str) -> HeldSet:
        if w.holds_fail:
            raise HoldsUnreadable("read failed")
        return w.holds.get(ns, HeldSet({}, {}))

    async def source_tags_of(org: str, ns: str, uris: list[str], **_: Any) -> dict[str, Any]:
        # As the store reads them: the tags of the newest version (argMax by version).
        if w.tags_fail:
            raise HoldsUnreadable("tag read failed")
        out: dict[str, Any] = {}
        for d in w.docs:
            if d.ns == ns and d.uri in uris:
                versions = [(d.revision - 1, d.older_sources), (d.revision, d.sources)]
                out[d.uri] = (frozenset(max(versions)[1]), d.title)
        return out

    async def stored_ids(
        org: str, namespaces: Any, emails: Any
    ) -> tuple[list[docs.StoredId], frozenset[str]]:
        w.reads.append(("S8", ""))
        rows = [r for r in w.stored if r.namespace in namespaces and r.email in emails]
        return rows, frozenset(w.stored_cut & set(namespaces))

    async def identified_ids(org: str, namespaces: Any, keyed: Any) -> docs.IdentifiedIds:
        w.reads.append(("S10", ""))
        w.identified_keys.append(dict(keyed))
        emails = set(keyed.values())
        return docs.IdentifiedIds(
            tuple(r for r in w.identified if r.namespace in namespaces and r.email in emails),
            tuple(u for u in w.identified_upstream if u.namespace in namespaces),
            frozenset(w.identified_cut & set(namespaces)),
        )

    async def ensure_entity_key() -> None:
        if w.key_unavailable:
            raise keyed_hash.EntityKeyUnavailable("the entity hash key is being drawn; retry")
        keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)

    async def member_names(
        space: docs.SlackSpace, ids: Any, *, deadline: float
    ) -> person_directory.MemberNames:
        w.names_asked.append((space.drawer.name, list(ids)))
        w.names_by.append(deadline)
        answer = w.directory.get(space.drawer.name)
        if isinstance(answer, Exception):
            raise answer
        return answer or person_directory.MemberNames()

    async def lookup(sources: Any, emails: Any, *, deadline: float) -> person_directory.Directory:
        w.accounts_asked.append(([s.name for s in sources], list(emails), deadline))
        return w.accounts

    def rows_matching(ns: str, logins: Any) -> list[dict[str, Any]]:
        wanted = {login.lower() for login in logins}
        return [r for login, r in w.code_rows.get(ns, []) if login.lower() in wanted]

    async def authors_by_namespace(
        org: str, namespaces: Any, logins: Any, *, limit: int, where: str = "", params: Any = None
    ) -> dict[str, list[str]]:
        w.code_namespaces_asked.append(list(namespaces))
        hidden = set((params or {}).get("ns_hidden") or ())
        wanted = {login.lower() for login in logins}
        found = {
            ns: sorted({login for login, _ in rows if login.lower() in wanted})
            for ns, rows in w.code_rows.items()
            if ns in namespaces and rows_matching(ns, logins) and ns not in hidden
        }
        return {ns: found[ns] for ns in sorted(found)[:limit]}

    async def admitted(scope: auth_context.OrgScopeFilter, names: Any) -> list[str]:
        hidden = set(scope.params.get("ns_hidden") or ())
        return sorted(ns for ns in names if ns not in hidden)

    async def rows_of(org: str, ns: str, logins: Any, *, limit: int) -> tuple[list[Any], int]:
        w.reads.append(("code", ns))
        rows = sorted(rows_matching(ns, logins), key=lambda r: r["time"], reverse=True)
        return rows[:limit], max(0, len(rows) - limit)

    async def find_decisions(org: str, ns: str, runs: Any, **_: Any) -> list[FoundDecision]:
        return [f for f in w.decisions if f.source_uri in runs]

    async def citing_counts(org: str, ns: str, uris: Any, *, excluding: Any) -> dict[str, int]:
        return {}

    async def judge_keys(org: str, keys: Any, quoted_of: Any, **kw: Any) -> dict[Any, Judged]:
        w.keys_read.append(frozenset(kw["person_keys"]))
        out: dict[Any, Judged] = {}
        for k in keys:
            found = [f for f in w.decisions if f.key == k]
            quoting = any(f.quoting for f in found)
            naming = any(f.naming for f in found)
            judged = "quoting" if quoting else "naming" if naming else ""
            out[k] = w.judged.get(k[4], Judged(judged))
        return out

    monkeypatch.setattr(authz, "row_in_scope", row_in_scope)
    monkeypatch.setattr(auth_context, "every_namespace_scope", every_namespace_scope)
    monkeypatch.setattr(speaker_items, "write_preview", write_preview)
    monkeypatch.setattr(auth_context, "restricted_namespaces_hidden_from", hidden_from)
    monkeypatch.setattr(sharing, "readable", readable)
    for name, fn in {
        "discussion_namespaces": discussion_namespaces,
        "namespaces_matching": namespaces_matching,
        "unchecked_counts_org": unchecked_counts_org,
        "titles_naming_org": titles_naming_org,
        "titles_naming": titles_naming,
        "sources_of": sources_of,
        "resolve_slack_org": resolve_slack_org,
        "owed_heads": owed_heads,
        "candidate_uris": candidate_uris,
        "deleted_candidate_uris": deleted_candidate_uris,
        "candidate_count": candidate_count,
        "pending_uris": pending_uris,
        "load_current": load_current,
        "load_deleted": load_deleted,
        "heads_of": heads_of,
        "top_labels": top_labels,
        "label_counts": label_counts,
        "stored_ids": stored_ids,
        "identified_ids": identified_ids,
    }.items():
        monkeypatch.setattr(docs, name, fn)
    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    monkeypatch.setattr(entity_key, "ensure", ensure_entity_key)
    monkeypatch.setattr(person_directory, "member_names", member_names)
    monkeypatch.setattr(person_directory, "lookup", lookup)
    monkeypatch.setattr(person_rows, "authors_by_namespace", authors_by_namespace)
    monkeypatch.setattr(person_rows, "rows_of", rows_of)
    monkeypatch.setattr(person_rows, "login_repositories", lambda org: dict(w.repositories))
    monkeypatch.setattr(person_rows, "histories_elsewhere", lambda org: dict(w.elsewhere))
    monkeypatch.setattr(auth_context, "admitted", admitted)
    monkeypatch.setattr(legal_holds, "held_set", held_set)
    monkeypatch.setattr(legal_holds.store, "source_tags_of", source_tags_of)
    monkeypatch.setattr(speaker_decisions, "find_decisions", find_decisions)
    monkeypatch.setattr(speaker_decisions, "citing_counts", citing_counts)
    monkeypatch.setattr(speaker_decisions, "judge_keys", judge_keys)

    async def linked_keys(org: str, scope: Any, store_ids: Any) -> dict[str, tuple[str, ...]]:
        w.linked_asked.append((scope.namespace, scope.origin, list(store_ids)))
        if w.linked_fail:
            raise RuntimeError("the records read failed")
        found = w.linked.get((scope.namespace, scope.origin), {})
        return {i: found[i] for i in store_ids if i in found}

    async def holding_pages(org: str, ns: str, person_keys: Any, *, limit: int) -> Any:
        w.keys_read.append(frozenset(person_keys))
        if keys := w.holding.get(ns, []):
            yield keys

    async def served_outcomes(org: str, keys: Any) -> dict[Any, tuple[str, str, str, Any]]:
        return {k: (k[4].removeprefix("decision."), "the outcome", "", ()) for k in keys}

    monkeypatch.setattr(sp, "linked_keys", linked_keys)
    monkeypatch.setattr(speaker_decisions, "holding_pages", holding_pages)
    monkeypatch.setattr(speaker_decisions, "served_outcomes", served_outcomes)

    async def no_derived(*_a: Any, **_kw: Any) -> list[Any]:
        # No document or memory records a derived_from link here (test_derived_preview).
        return []

    for name in ("documents_from", "memory_edges", "memory_heads", "links_into"):
        monkeypatch.setattr(derived_rows, name, no_derived)

    async def no_sets(*_a: Any, **_kw: Any) -> dict[Any, Any]:
        # No label set carries one of the person's copies behind a mirror line here.
        return {}

    monkeypatch.setattr(label_state, "sets_carrying", no_sets)

    async def fleet_at_cached(migration: int) -> bool:
        w.fleet_asked.append(migration)
        return w.fleet_ready

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at_cached)

    async def outside_counts(org: str, nss: Any, person: Any, **_: Any) -> dict[str, int]:
        w.outside_asked.append((None if nss is None else list(nss), sorted(person)))
        return {
            ns: len(rows) for ns, rows in w.outside.items() if rows and (nss is None or ns in nss)
        }

    async def outside_listed(
        org: str, nss: Any, person: Any, *, kinds: Any, limit: int, after: Any = None, **_: Any
    ) -> list[outside_rows.Listed]:
        rows = sorted(
            (r for ns in nss for r in w.outside.get(ns, []) if r.kind in kinds),
            key=lambda r: (r.namespace, r.row_key),
        )
        return [r for r in rows if after is None or (r.namespace, r.row_key) > after][:limit]

    monkeypatch.setattr(outside_rows, "counts", outside_counts)
    monkeypatch.setattr(outside_rows, "listed", outside_listed)
    return w


def _ana(ns: str = "eng", uri: str = "zoom://1/a", **kw: Any) -> Doc:
    """A transcript where Ana speaks by her email, and Ben names her."""
    return Doc(
        ns=ns,
        uri=uri,
        title=kw.pop("title", "Weekly planning"),
        participants=[("Ana Ruiz", "ana@acme.com", ""), ("Ben", "ben@acme.com", "")],
        turns=[
            ("Ana Ruiz", 0, "we ship the billing change on friday after the review"),
            ("Ben", 1, "thanks Ana Ruiz, agreed"),
            ("Ana R.", 0, "and the docs follow next week"),
        ],
        **kw,
    )


async def _preview(world: World, caller: AuthInfo | None = NS_ADMIN, **kw: Any) -> Any:
    return await sp.speaker_preview(_input(**kw), caller=caller)


def built_uid_hashes(identifiers: dict[str, Any], answer: Any) -> list[str]:
    """The upstream id hashes of the request `speaker_request_from_preview` builds from
    the answer to a preview of `identifiers`: what the confirmation of it judges the
    copies earlier erasures left by. ValueError when it names the person by nothing."""
    preview = {"request": {"identifiers": identifiers}, "answer": answer.model_dump(mode="json")}
    body = speaker_request_from_preview(preview, requester="ops@acme.com")
    uids = json.loads(body["scope_value"])["identifiers"].get("upstream_ids") or []
    return sorted(person_hash(ORG, "uid", u) for u in uids)


# ============================================================
# Who may preview which namespaces
# ============================================================


async def test_a_namespace_admin_previews_their_namespace(world: World) -> None:
    world.docs = [_ana()]
    out = await _preview(world)
    [block] = out.namespaces
    [doc] = block.documents
    assert (doc.source_uri, doc.match_basis, doc.turns) == ("zoom://1/a", "email", 2)
    assert doc.matched_names == ["Ana Ruiz", "Ana R."]
    assert doc.selected_names == ["Ana Ruiz", "Ana R."]
    assert block.mentions == 1
    assert len(out.preview_sha256) == 64


async def test_a_caller_without_admin_is_refused(world: World) -> None:
    world.admin_of = set()
    with pytest.raises(AuthInsufficientError, match="Previewing an erasure needs admin on 'eng'."):
        await _preview(world, caller=_auth(Role.VIEWER))


async def test_a_preview_through_another_party_is_refused_where_a_class_is_hidden(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a preview, on its first call or a later one, reads a document, writes
    its record or names a title for a request a field class of a namespace it searches is
    hidden from, here the second of two, which the refusal names: an admin under an
    audience, an agent of a bot, a person whose call runs through a bot, or a person or a
    bot on a call a trusted caller carries; when it refuses the admin alone, or the same
    requests once each grant that lacked the class lists it; when the refusal names a
    value or a party of the request; or when a caller who administers neither namespace
    is told of the class. The world stands in for the gate's answer on who administers a
    namespace, and the case for the org-wide view a preview of two needs. The request
    under an audience is built past the gate, which answers a narrowed audience for this
    op (403 `audience_unsupported`) before the handler runs."""
    world.admin_of, world.discussion = {"a", "b"}, ["a", "b"]
    world.docs = [
        _ana(ns="a", uri="doc://made-up/one"),
        _ana(ns="b", uri="doc://made-up/two", title="Call with ACME-7"),
    ]
    parties_world(
        monkeypatch, [Declaration("b", "customer", "customer_id", "facet:plans/customer")]
    )

    async def no_record(org: str, preview_id: str, **_: Any) -> None:
        return None

    def titles(answer: Any) -> list[tuple[str, list[str]]]:
        return [(b.namespace, [d.title for d in b.documents]) for b in answer.namespaces]

    monkeypatch.setattr(sp.speaker_added, "person_record", no_record)
    # A preview of two namespaces needs the org-wide view: whoever administers both holds it.
    monkeypatch.setattr(authz, "org_reach", lambda auth, org: world.admin_of == {"a", "b"})
    both = ["a", "b"]
    listed = [("a", ["Weekly planning"]), ("b", ["Call with ACME-7"])]
    alone = principal("admin", org=ORG, namespaces=("a", "b"), subject="ci", service_account=False)
    with acting_as(alone):
        served = await _preview(world, caller=alone, namespaces=both)
        with pytest.raises(PreconditionFailedError):
            await _preview(world, caller=alone, namespaces=both, preview_id=served.preview_id)
    assert titles(served) == listed
    assert world.reads and world.record

    world.reads.clear()
    world.record.clear()
    requests = await requests_with_another_party(
        monkeypatch, "erasure.speaker_preview", org=ORG, namespace="b"
    )
    assert len(requests) == 5
    for auth, bound in requests:
        for later in ({}, {"preview_id": served.preview_id}):
            with acting_as(auth), reach.bound(bound, metered=False):
                with pytest.raises(AuthInsufficientError) as refused:
                    await _preview(world, caller=auth, namespaces=both, **later)
            assert refused.value.status_code == 403
            assert refused.value.extra == {"reason": "field_class_not_granted"}
            message = refused.value.message
            assert "erasure.speaker_preview" in message and "'customer_id'" in message
            assert "namespace 'b'" in message and "namespace 'a'" not in message
            assert sp.speaker_added._SENT_ALONE in message and field_masking._GRANT_STEP in message
            named = ("ACME-7", "helper", "group:g", "u1", "gateway")
            assert not any(word in message for word in named)
    assert world.reads == [] and world.record == {}

    # The class check runs after the admin check, on a first call and on a later one: a
    # caller who administers neither namespace gets that refusal, which names no class.
    world.admin_of = set()
    auth, bound = requests[0]
    for later in ({}, {"preview_id": served.preview_id}):
        with acting_as(auth), reach.bound(bound, metered=False):
            with pytest.raises(AuthInsufficientError) as no_admin:
                await _preview(world, caller=auth, namespaces=both, **later)
        assert no_admin.value.extra.get("reason") != "field_class_not_granted"
        assert "customer_id" not in no_admin.value.message
    world.admin_of = {"a", "b"}

    async def listing_the_class(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={"b": 1}, classes={"b": frozenset({"customer_id"})})

    async def classes_listed(org: str, subjects: Any, namespace: str) -> frozenset[str]:
        return frozenset({"customer_id"})

    monkeypatch.setattr(grant_cache, "grant_map", listing_the_class)
    monkeypatch.setattr(sharing, "granted_classes", classes_listed)
    for auth, bound in requests:
        with acting_as(auth), reach.bound(bound, metered=False):
            again = await _preview(world, caller=auth, namespaces=both)
        assert titles(again) == listed
        assert again.preview_sha256 == served.preview_sha256


async def test_several_namespaces_need_an_org_admin(world: World) -> None:
    world.admin_of = {"eng", "ops"}
    with pytest.raises(
        AuthInsufficientError, match="Erasing across namespaces needs an org admin of org 'acme'"
    ):
        await _preview(world, namespaces=["eng", "ops"])


async def test_an_org_admin_of_every_org_previews_no_speaker_across_namespaces(
    world: World,
) -> None:
    """An org admin administers its own org: a token of `*` that holds org_admin has no
    org-wide view (`authz.org_reach`), so a preview across its claim's namespaces, or under
    `["*"]`, is refused, though it administers each of them by its claim."""
    world.admin_of = {"eng", "ops"}
    wide = replace(ORG_ADMIN, org="*")
    for named in (["eng", "ops"], ["*"]):
        with pytest.raises(AuthInsufficientError, match="needs an org admin of org 'acme'"):
            await _preview(world, caller=wide, namespaces=named)


async def test_every_namespace_for_an_org_admin_leaves_out_the_hidden_ones(world: World) -> None:
    world.discussion = ["eng", "r", "ops"]
    world.hidden = ["r"]
    world.docs = [_ana("eng"), _ana("r"), _ana("ops")]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert [b.namespace for b in out.namespaces] == ["eng", "ops"]
    assert out.unchecked_namespaces == []


async def test_an_org_admin_searches_no_repository_its_reach_does_not_cover(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under `["*"]` the repository is left out, by name it is refused as a hidden
    restricted namespace is, and an unread registry refuses the preview."""
    from unittest.mock import AsyncMock

    repositories = AsyncMock(return_value=["code-closed"])
    monkeypatch.setattr(auth_context, "repositories_hidden", repositories)
    world.discussion = ["eng", "code-closed"]
    world.docs = [_ana("eng"), _ana("code-closed")]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert [b.namespace for b in out.namespaces] == ["eng"]
    world.admin_of = set()
    with pytest.raises(AuthInsufficientError, match="needs admin on 'code-closed'"):
        await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "code-closed"])
    repositories.return_value = ["*"]
    with pytest.raises(AuthInsufficientError, match="classification unavailable"):
        await _preview(world, caller=ORG_ADMIN, namespaces=["*"])


async def test_an_org_admin_is_refused_a_hidden_restricted_namespace_by_name(world: World) -> None:
    world.admin_of, world.hidden = set(), ["r"]
    for named in (["r"], ["eng", "r"]):
        world.reads.clear()
        with pytest.raises(
            AuthInsufficientError, match="Previewing an erasure needs admin on 'r'."
        ):
            await _preview(world, caller=ORG_ADMIN, namespaces=named)
        assert not [r for r in world.reads if r[0] in ("S1", "S1m", "page")]


async def test_an_org_admin_who_administers_the_restricted_namespace_previews_it(
    world: World,
) -> None:
    world.admin_of, world.hidden = {"r"}, []
    world.docs = [_ana("r")]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["r"])
    assert [d.source_uri for d in out.namespaces[0].documents] == ["zoom://1/a"]


async def test_an_org_admin_is_refused_a_collection_it_may_not_read(world: World) -> None:
    collection = f"{COLLECTION_PREFIX}team"
    world.admin_of = set()
    with pytest.raises(AuthInsufficientError, match=f"needs admin on '{collection}'"):
        await _preview(world, caller=ORG_ADMIN, namespaces=[collection])
    world.readable = [collection]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=[collection])
    assert out.namespaces[0].namespace == collection


async def test_a_platform_admin_previews_no_collection_without_an_admin_grant(
    world: World,
) -> None:
    """Fails when a platform admin, which holds no role in the org, previews an erasure of a
    collection it holds no admin grant on."""
    collection = f"{COLLECTION_PREFIX}team"
    world.admin_of = set()
    with pytest.raises(AuthInsufficientError, match=f"needs admin on '{collection}'"):
        await _preview(world, caller=PLATFORM_ADMIN, namespaces=[collection])


async def test_unknown_restricted_namespaces_refuse_the_org_wide_view(world: World) -> None:
    world.admin_of, world.hidden = set(), ["*"]
    with pytest.raises(AuthInsufficientError, match="needs admin on 'eng'"):
        await _preview(world, caller=ORG_ADMIN, namespaces=["eng"])
    with pytest.raises(AuthInsufficientError, match="namespace classification unavailable"):
        await _preview(world, caller=ORG_ADMIN, namespaces=["*"])


async def test_a_view_a_failed_read_cut_refuses_the_preview_as_the_servers(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a view a failed sharing read cut is answered as whole: a named collection
    it leaves out is refused with no mark, and `["*"]` searches fewer namespaces than the
    caller reads and answers. Both refuse as for a view that cannot be told, marked the
    server's; a named namespace the cut view reaches is still previewed, unmarked."""
    from contextvars import ContextVar

    from server.auth import fail_closed

    collection = f"{COLLECTION_PREFIX}team"
    marks: list[None] = []

    async def cut(auth: Any, org: str) -> list[str]:
        fail_closed.note_unreadable()  # `sharing.readable` failed: the own collection alone
        return []

    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(sp, "note_answered_unverified", lambda: marks.append(None))
    monkeypatch.setattr(sharing, "readable", cut)
    world.admin_of = set()
    world.docs = [_ana("eng")]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng"])
    assert [b.namespace for b in out.namespaces] == ["eng"] and marks == []
    with pytest.raises(AuthInsufficientError, match=f"needs admin on '{collection}'"):
        await _preview(world, caller=ORG_ADMIN, namespaces=["eng", collection])
    assert len(marks) == 1
    world.discussion = ["eng", collection]
    with pytest.raises(AuthInsufficientError, match="your view of its namespaces cannot be read"):
        await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert len(marks) == 2


async def test_an_org_scope_a_failed_read_cut_refuses_a_star_preview_as_the_servers(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `["*"]` searches an org scope a failed read cut, though the view read
    whole: the scope reads the restricted namespaces, the repositories and the shares again,
    and would search fewer namespaces than the caller reads. It refuses as a cut view does,
    marked the server's."""
    from contextvars import ContextVar

    from server.auth import fail_closed

    marks: list[None] = []

    async def cut_scope(org: str) -> auth_context.OrgScopeFilter:
        fail_closed.note_unreadable()  # a read the scope needs failed
        return auth_context.OrgScopeFilter(accessible=True, where="", params={}, hidden=())

    monkeypatch.setattr(request_work, "unreadable_read", ContextVar("unreadable", default=False))
    monkeypatch.setattr(sp, "note_answered_unverified", lambda: marks.append(None))
    monkeypatch.setattr(auth_context, "every_namespace_scope", cut_scope)
    world.admin_of = set()
    world.discussion = ["eng"]
    world.docs = [_ana("eng")]
    with pytest.raises(AuthInsufficientError, match="your view of its namespaces cannot be read"):
        await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert len(marks) == 1


async def test_a_namespace_admin_reads_no_org_wide_view(world: World) -> None:
    await _preview(world)
    assert world.hidden_asked == 0


async def test_a_reserved_namespace_is_never_searched_nor_named(world: World) -> None:
    world.discussion = ["eng", RESERVED]
    world.docs = [_ana("eng"), _ana(RESERVED)]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert [b.namespace for b in out.namespaces] == ["eng"]
    assert RESERVED not in out.unchecked_namespaces
    with pytest.raises(AuthInsufficientError, match="reserved"):
        await _preview(world, caller=ORG_ADMIN, namespaces=[RESERVED])


async def test_past_500_namespaces_the_rest_are_unchecked(world: World) -> None:
    world.discussion = [f"ns{i:03d}" for i in range(501)]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert len(out.namespaces) == 500
    assert out.unchecked_namespaces == ["ns500"]
    assert out.truncated and out.leads_with_unchecked


@pytest.mark.parametrize(
    "carried",
    [
        {"earlier_revisions": {"eng": {"zoom://1/a": -1}}},
        {"earlier": {"eng": {"zoom://1/a": ["a" * 65]}}},
        {"earlier": {"eng": {"zoom://1/a": ["a" * 64] * 50_001}}},
        {"selection": {"eng": {"zoom://1/a": ["Ana"] * 201}}},
        {"selection": {"eng": {"zoom://1/a": ["A" * 1025]}}},
        {"selection": {"eng": {"z" * 2049: ["Ana"]}}},
    ],
)
def test_what_an_earlier_answer_carries_is_bounded(carried: dict[str, Any]) -> None:
    with pytest.raises(PydanticValidationError):
        _input(**carried)


async def test_past_the_setting_an_org_wide_preview_is_refused_naming_none(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "erasure_preview_org_max_namespaces", 10_000)
    world.discussion = [f"ns{i:05d}" for i in range(10_001)]
    with pytest.raises(ValidationError) as e:
        await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert e.value.extra == {"reason": "preview_org_too_large"}
    assert "erasure_preview_org_max_namespaces" in str(e.value)
    assert "ns0" not in str(e.value) and "10,001" not in str(e.value)
    assert not [r for r in world.reads if r[0] == "S1m"]


async def test_a_selection_naming_a_namespace_not_searched_is_refused(world: World) -> None:
    with pytest.raises(ValidationError, match="does not search"):
        await _preview(world, selection={"ops": {"zoom://1/a": []}})


# ============================================================
# What could not be checked
# ============================================================


async def test_nothing_matched_and_transcripts_without_emails_lead_with_the_gap(
    world: World,
) -> None:
    world.counts = {"eng": {"source:Weekly": {"no_emails": 412}}}
    world.sources = docs.SpeakerSources(
        ORG, (), {("eng", "Weekly"): "recording"}, frozenset({("eng", "Weekly")})
    )
    out = await _preview(world)
    [u] = out.namespaces[0].unchecked
    assert (u.reason, u.documents, u.source_name) == ("no_participant_emails", 412, "Weekly")
    assert u.hint.startswith("Weekly (Zoom): 412 transcripts have no attendee emails because")
    assert out.leads_with_unchecked


async def test_a_mirror_line_is_the_same_with_or_without_the_persons_items(world: World) -> None:
    """Fails when a mirror's line is left out where the person has no items there, differs
    with the count of their items, counts them for any caller with auth on (a platform
    admin included), or does not name the source whose copies its switch off `mirrored` is
    retiring."""
    world.admin_of = {"eng"}
    world.sources = docs.SpeakerSources(
        ORG,
        (),
        {},
        frozenset(),
        mirrors={"eng": {MIRROR: ("Team Drive", "Wiki")}},
        retiring=frozenset({("eng", "Wiki"), ("ops", "Team Drive")}),
    )
    lines = []
    for docs_there in ([], [_ana(ns=MIRROR, uri=f"zoom://m/{i}") for i in range(37)]):
        world.docs = docs_there
        out = await _preview(world)
        [line] = out.namespaces[0].mirrors
        lines.append(line.model_dump())
        assert out.namespaces[0].unchecked == []
    assert lines[0] == lines[1]
    assert lines[0] == {
        "code": MIRROR,
        "sources": ["Team Drive", "Wiki"],
        "retiring": ["Wiki"],
        "count": None,
        "derived": None,
    }
    world.admin_of = {"eng"}
    out = await _preview(world, caller=PLATFORM_ADMIN)
    assert out.namespaces[0].mirrors[0].count is None
    out = await _preview(world, caller=None)  # auth off: the server's one user
    assert (out.namespaces[0].mirrors[0].count, out.namespaces[0].mirrors[0].derived) == (37, 0)


def _mirrored_world(world: World, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """A block with no item of its own whose mirror line keeps one of Ana's copies, a copy
    naming only Ben, and one S1 still lists that is gone when loaded; each read of the
    rows built from copies, by statement."""
    asked: dict[str, list[Any]] = {"documents_from": [], "sets_carrying": []}

    async def documents_from(org: str, items: Any, **_: Any) -> list[Any]:
        asked["documents_from"].append(list(items))
        return []

    async def sets_carrying(org: str, items: Any) -> dict[Any, Any]:
        asked["sets_carrying"].append(sorted(items))
        return {}

    s1 = docs.candidate_uris

    async def candidate_uris(org: str, ns: str, keys: Any, *, limit: int) -> list[str]:
        found = await s1(org, ns, keys, limit=limit)
        return sorted([*found, "zoom://m/gone"])[:limit] if ns == MIRROR else found

    monkeypatch.setattr(derived_rows, "documents_from", documents_from)
    monkeypatch.setattr(label_state, "sets_carrying", sets_carrying)
    monkeypatch.setattr(docs, "candidate_uris", candidate_uris)
    world.sources = docs.SpeakerSources(
        ORG, (), {}, frozenset(), mirrors={"eng": {MIRROR: ("Team Drive",)}}
    )
    other = Doc(MIRROR, "zoom://m/other", "Standup", [("Ben", "ben@acme.com", "")], [])
    world.docs = [_ana(ns=MIRROR, uri="zoom://m/1"), other]
    return asked


async def test_the_persons_copies_behind_a_mirror_line_are_searched_from_and_kept_out(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rows built from the person's copies behind a mirror line are not
    looked for from the copies whose turn map names them (here in a block with no item of
    its own), are looked for from a copy that does not, a matched copy is not recorded
    under its mirror with the runs of the person's words there (which a confirmation
    judges a row built from it on), one that does not match is, or the line or the block
    says anything of them to a namespace admin."""
    asked = _mirrored_world(world, monkeypatch)
    before = await _preview(world)
    copy = (MIRROR, "zoom://m/1")
    assert asked == {"documents_from": [[copy]], "sets_carrying": [[ItemRef(*copy)]]}
    assert world.fleet_asked == [PERSON_PER_ITEM_MIGRATION]
    assert _rows(world, speaker_items.PREVIEW_DOC)[copy] == {"state": speaker_items.MIRROR_STATE}
    said = [w for s, _r, w in _ana().turns if s.startswith("Ana")]
    assert _rows(world, speaker_items.PREVIEW_RUNS)[copy] == {
        "runs": sorted(sm.text_run_hashes(ORG, said))
    }
    assert sorted(k[1:] for k in world.record if k[2] == MIRROR) == [
        (speaker_items.PREVIEW_DOC, MIRROR, copy[1]),
        (speaker_items.PREVIEW_RUNS, MIRROR, copy[1]),
    ]
    [block] = before.namespaces
    assert (block.documents, block.derived_rows, block.derived_more) == ([], [], 0)
    assert before.truncated is False
    world.docs = world.docs[1:]
    after = await _preview(world)
    assert after.namespaces[0].mirrors == block.mirrors


async def test_a_copy_that_names_the_person_by_a_name_alone_is_neither_recorded_nor_searched(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a copy behind a mirror line whose turn map names Ana by a name alone,
    which the mirror's rewrite leaves since another person may share the name, is recorded
    with the runs of that speaker's words or searched from: a row quoting a namesake would
    be listed and erased with an included line."""
    asked = _mirrored_world(world, monkeypatch)
    words = "the budget review moves to thursday"
    namesake = Doc(MIRROR, "zoom://m/namesake", "Offsite", [("Ana Ruiz", "", "")], [])
    namesake.turns = [("Ana Ruiz", 0, words)]
    world.docs.append(namesake)
    ids = _ids(emails=["ana@acme.com"], speaker_names=["Ana Ruiz"])
    await _preview(world, identifiers=ids)
    copy = (MIRROR, "zoom://m/1")
    assert ("S1", MIRROR) in world.reads
    assert asked == {"documents_from": [[copy]], "sets_carrying": [[ItemRef(*copy)]]}
    assert {key for (_id, _k, ns, key) in world.record if ns == MIRROR} == {copy[1]}


async def test_the_copies_are_searched_only_once_every_process_checks_their_rows(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a live process runs a build before PERSON_PER_ITEM_MIGRATION, whose export
    would serve a row built from a copy to any admin of its namespace, no copy is read or
    recorded and no row is found through one."""
    asked = _mirrored_world(world, monkeypatch)
    world.fleet_ready = False
    out = await _preview(world)
    assert asked == {"documents_from": [], "sets_carrying": []}
    assert ("S1", MIRROR) not in world.reads
    assert not [key for key in world.record if key[2] == MIRROR]
    assert world.fleet_asked == [PERSON_PER_ITEM_MIGRATION]
    assert out.namespaces[0].mirrors[0].model_dump()["sources"] == ["Team Drive"]


async def test_copies_past_the_bound_cut_the_answer_with_auth_off_alone(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirror holding more of the person's copies than the search reads sets
    `truncated` for a requester who sees the line's count, and for no one else, whom it
    would tell how many copies the person has there."""
    asked = _mirrored_world(world, monkeypatch)
    world.docs.append(_ana(ns=MIRROR, uri="zoom://m/2"))
    monkeypatch.setattr(sp, "MAX_PREVIEW_DOCUMENTS", 2)
    assert (await _preview(world)).truncated is False
    assert (await _preview(world, caller=None)).truncated is True
    # The copy past the bound is not read.
    assert asked["documents_from"][-1] == [(MIRROR, "zoom://m/1"), (MIRROR, "zoom://m/2")]
    monkeypatch.setattr(sp, "MAX_PREVIEW_DOCUMENTS", 3)
    assert (await _preview(world, caller=None)).truncated is False


async def test_a_copy_past_the_bound_goes_with_its_line_as_one_within_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two documents of the mirror behind the block's line are built from its listed
    item and quote Ana there. One is a copy of hers past the bound the search from the
    line reads: it goes with its line, as a copy within the bound does, and is never a
    derived row. The other's turn map names only Ben: it is a derived row stored in the
    mirror, counted on the line with auth off."""
    _mirrored_world(world, monkeypatch)
    listed, past = _ana(), _ana(ns=MIRROR, uri="zoom://m/2")
    said = listed.turns[0][2]
    recap = Doc(MIRROR, "zoom://m/recap", "Recap", [("Ben", "ben@acme.com", "")], [])
    recap.turns = [("Ben", 1, f"Ana said {said}")]
    world.docs += [listed, past, recap]
    monkeypatch.setattr(sp, "MAX_PREVIEW_DOCUMENTS", 1)

    async def documents_from(org: str, items: Any, **_: Any) -> list[Any]:
        built = [] if ("eng", listed.uri) not in items else [past.uri, recap.uri]
        return [derived_rows.DocumentLink(MIRROR, uri, "eng", listed.uri) for uri in built]

    async def derived_heads(org: str, ns: str, uris: Any) -> dict[str, DocumentRow]:
        return {d.uri: d.row() for d in world.live(ns) if d.uri in uris}

    monkeypatch.setattr(derived_rows, "documents_from", documents_from)
    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    out = await _preview(world, caller=None)
    derived = [k for _p, kind, _ns, k in world.record if kind == speaker_items.PREVIEW_DERIVED]
    assert derived == [derived_rows.document_key(MIRROR, recap.uri)]
    assert out.namespaces[0].mirrors[0].derived == 1


def _built_in_mirror(world: World, monkeypatch: pytest.MonkeyPatch, *built: Doc) -> Doc:
    """Ana's listed item in the block's namespace, and the documents of the mirror behind
    its line built from it (`built`), as the derived-row reads find them."""
    listed = _ana()
    world.docs += [listed, *built]

    async def documents_from(org: str, items: Any, **_: Any) -> list[Any]:
        found = [d.uri for d in built] if ("eng", listed.uri) in items else []
        return [derived_rows.DocumentLink(MIRROR, uri, "eng", listed.uri) for uri in found]

    async def derived_heads(org: str, ns: str, uris: Any) -> dict[str, DocumentRow]:
        return {d.uri: d.row() for d in world.live(ns) if d.uri in uris}

    monkeypatch.setattr(derived_rows, "documents_from", documents_from)
    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    return listed


def _derived_keys(world: World) -> list[str]:
    return [k for _p, kind, _ns, k in world.record if kind == speaker_items.PREVIEW_DERIVED]


async def test_a_copy_found_as_a_derived_row_goes_with_its_line_while_the_search_waits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While a live process runs a build before PERSON_PER_ITEM_MIGRATION, the search from
    the line reads no copy; a copy of Ana's behind it that a link from her listed item
    finds is still no derived row, as it goes with its line. A document there whose turn
    map names only Ben is one, counted on the line with auth off."""
    _mirrored_world(world, monkeypatch)
    world.fleet_ready = False
    copy = _ana(ns=MIRROR, uri="zoom://m/2")
    recap = Doc(MIRROR, "zoom://m/recap", "Recap", [("Ben", "ben@acme.com", "")], [])
    recap.turns = [("Ben", 1, f"Ana said {_ana().turns[0][2]}")]
    _built_in_mirror(world, monkeypatch, copy, recap)
    out = await _preview(world, caller=None)
    assert ("S1", MIRROR) not in world.reads
    assert _derived_keys(world) == [derived_rows.document_key(MIRROR, recap.uri)]
    assert out.namespaces[0].mirrors[0].derived == 1


async def test_a_mirror_document_naming_the_person_by_a_name_alone_stays_a_derived_row(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document behind the line, built from Ana's listed item and quoting her
    there, whose turn map names her by a name alone (a namesake's words, as far as the
    erasure knows, so no copy of hers the line's rewrite takes), is dropped from the
    derived rows: no confirmation would judge or erase it, whatever lines it includes."""
    _mirrored_world(world, monkeypatch)
    said = _ana().turns[0][2]
    namesake = Doc(MIRROR, "zoom://m/namesake", "Recap", [("Ana Ruiz", "", "")], [])
    namesake.turns = [("Ana Ruiz", 0, f"as noted, {said}")]
    _built_in_mirror(world, monkeypatch, namesake)
    ids = _ids(emails=["ana@acme.com"], speaker_names=["Ana Ruiz"])
    out = await _preview(world, caller=None, identifiers=ids)
    assert _derived_keys(world) == [derived_rows.document_key(MIRROR, namesake.uri)]
    assert (
        _rows(world, speaker_items.PREVIEW_DERIVED)[
            ("eng", derived_rows.document_key(MIRROR, namesake.uri))
        ]["basis"]
        == "quotes"
    )
    assert out.namespaces[0].mirrors[0].derived == 1


async def test_a_document_linked_past_the_bound_is_hidden_from_a_namespace_admin_too(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document of the block's namespace built from its listed item, quoting Ana there,
    also links to a copy of hers past the bound the search from the line reads. A
    namespace admin, whom the answer does not tell the search was cut, is not shown it,
    nor is the server's one user with auth off, for whom it counts on the line. Linked to
    no document of the mirror, it is listed."""
    _mirrored_world(world, monkeypatch)
    listed, past = _ana(), _ana(ns=MIRROR, uri="zoom://m/2")
    recap = Doc("eng", "wiki://acme/recap", "Recap", [("Ben", "ben@acme.com", "")], [])
    recap.turns = [("Ben", 1, f"Ana said {listed.turns[0][2]}")]
    world.docs += [listed, past, recap]
    monkeypatch.setattr(sp, "MAX_PREVIEW_DOCUMENTS", 1)
    links = [derived_rows.DocumentLink("eng", recap.uri, MIRROR, past.uri)]

    async def documents_from(org: str, items: Any, **_: Any) -> list[Any]:
        built = [recap.uri] if ("eng", listed.uri) in items else []
        return [derived_rows.DocumentLink("eng", uri, "eng", listed.uri) for uri in built]

    async def links_into(org: str, documents: Any, mirrors: Any, **_: Any) -> list[Any]:
        return [
            link
            for link in links
            if (link.namespace, link.source_uri) in documents and link.item_namespace in mirrors
        ]

    async def derived_heads(org: str, ns: str, uris: Any) -> dict[str, DocumentRow]:
        return {d.uri: d.row() for d in world.live(ns) if d.uri in uris}

    monkeypatch.setattr(derived_rows, "documents_from", documents_from)
    monkeypatch.setattr(derived_rows, "links_into", links_into)
    monkeypatch.setattr(docs, "derived_heads", derived_heads)
    out = await _preview(world)
    [block] = out.namespaces
    assert (block.derived_rows, block.derived_more, out.truncated) == ([], 0, False)
    admin = await _preview(world, caller=None)
    assert admin.namespaces[0].derived_rows == [] and admin.namespaces[0].mirrors[0].derived == 1
    links.clear()
    assert [r.key for r in (await _preview(world)).namespaces[0].derived_rows] == [recap.uri]


async def test_a_mirror_whose_count_is_hidden_leads_with_what_could_not_be_checked(
    world: World,
) -> None:
    """Fails when nothing matched and a mirror line whose count the caller may not see
    reads as checked: the answer would lead with "no match" though the mirror's copies
    were not searched for this caller."""
    world.sources = docs.SpeakerSources(
        ORG, (), {}, frozenset(), mirrors={"eng": {MIRROR: ("Team Drive",)}}
    )
    out = await _preview(world)
    assert (out.namespaces[0].unchecked, out.leads_with_unchecked) == ([], True)
    out = await _preview(world, caller=None)
    assert (out.namespaces[0].mirrors[0].count, out.leads_with_unchecked) == (0, False)


async def test_the_sources_read_group_the_per_item_sources_by_their_namespaces_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a per-item source (a Drive source shared per file, a worker's mirrored
    one, or a worker's switched to namespace access with copies left in the mirror) is left
    out of its namespace's live mirror's line, a namespace-wide source or a worker's with
    no copy there is put on one, a per-item source of a namespace with no live mirror yet
    (it holds no copy) gets a line, or the line waits for a `mirror` the registry row never
    stores."""
    from server.knowledge.domain.assigned_source import (
        AssignedItem,
        AssignedSourceConfig,
        encode_assigned_source,
    )
    from server.knowledge.domain.sources import KnowledgeSource

    def assigned(name: str, access: str) -> KnowledgeSource:
        return encode_assigned_source(
            org=ORG,
            namespace="eng",
            name=name,
            source_id=f"11111111-2222-4333-8444-{len(name):012d}",
            worker_subject="sa:fleet:scout",
            registrant="sa:host",
            access=access,
            config=AssignedSourceConfig(
                version=1,
                reader="pages",
                ref="notes-1",
                generation=1,
                profile_digest="ab" * 32,
                selection="selected",
                changed_since=False,
                max_documents=10,
                paused=False,
            ),
            items=(AssignedItem(id="page-1"),),
        )

    def drive(name: str, ns: str = "eng") -> KnowledgeSource:
        return KnowledgeSource(
            org=ORG,
            namespace=ns,
            name=name,
            kind="gdrive",
            source_id=f"99999999-2222-4333-8444-{len(name):012d}",
            access="mirrored",
        )

    found = [
        assigned("Wiki", "mirrored"),
        assigned("Notes", "namespace"),
        assigned("Drafts", "namespace"),
        drive("Team Drive"),
        replace(drive("Shared Drive"), access="namespace"),
        drive("New Drive", ns="ops"),
    ]
    asked: list[list[str]] = []

    async def active_sources_in(org: str, namespaces: list[str]) -> list[KnowledgeSource]:
        return found

    async def mirrors_of(org: str, namespaces: list[str], *, live_only: bool) -> dict[str, str]:
        asked.append(namespaces)
        assert live_only
        return {MIRROR: "eng"}

    counted: list[list[str]] = []
    ids = {s.source_id: s.name for s in found}

    async def holding_at(org: str, home: str, source_ids: list[str]) -> set[str]:
        counted.append(sorted(ids[i] for i in source_ids))
        assert home == MIRROR
        # Those a switch left until they are retired.
        return {i for i in source_ids if ids[i] == "Notes"}

    monkeypatch.setattr(docs.sources_store, "active_sources_in", active_sources_in)
    monkeypatch.setattr(app_mirrors, "mirrors_of", mirrors_of)
    monkeypatch.setattr(source_retirements, "holding_at", holding_at)
    srcs = await docs.sources_of(ORG, ["eng", "ops"])
    assert srcs.mirrors == {"eng": {MIRROR: ("Notes", "Team Drive", "Wiki")}}
    assert srcs.retiring == frozenset({("eng", "Notes")})
    assert asked == [["eng", "ops"]]  # one read, of the namespaces holding a per-item source
    assert counted == [["Drafts", "Notes"]]  # a worker's at namespace access only, at once


async def test_a_transcript_with_no_map_is_counted_for_an_email_preview(world: World) -> None:
    world.counts = {"eng": {"source:Weekly": {"no_map": 2}}}
    world.docs = [replace(_ana(), mapped=False)]
    out = await _preview(world)
    assert out.namespaces[0].documents == []
    assert [(u.reason, u.documents) for u in out.namespaces[0].unchecked] == [
        ("no_participants_stored", 2)
    ]
    assert "the store no longer had it" in out.namespaces[0].unchecked[0].hint


async def test_a_zoom_app_without_the_participants_scope_is_named(world: World) -> None:
    """Such a credential stores no participant list, so its transcripts count as having
    none, and the line says why."""
    world.counts = {"eng": {"source:Weekly": {"no_participants": 3}}}
    world.sources = docs.SpeakerSources(
        ORG, (), {("eng", "Weekly"): "recording"}, frozenset({("eng", "Weekly")})
    )
    out = await _preview(world)
    [u] = out.namespaces[0].unchecked
    assert (u.reason, u.documents) == ("no_participants_stored", 3)
    assert u.hint == (
        "Weekly (Zoom): 3 transcripts have no participant list because the app lacks the "
        "participants scope. Add the name as it appears in transcripts to search them."
    )
    # A head with no map yet may be waiting for its turn times instead.
    world.counts = {"eng": {"source:Weekly": {"no_participants": 3, "no_map": 1}}}
    [u] = (await _preview(world)).namespaces[0].unchecked
    assert u.documents == 4
    assert "(the app lacks the participants scope, or turn times are still being added)" in u.hint


async def test_a_names_preview_reads_the_paragraphs_of_an_unmapped_transcript(world: World) -> None:
    world.counts = {"eng": {"source:Weekly": {"no_map": 1}}}
    world.docs = [replace(_ana(), mapped=False)]
    out = await _preview(world, identifiers=_ids(speaker_names=["Ana Ruiz"]))
    [doc] = out.namespaces[0].documents
    assert (doc.match_basis, doc.turns) == ("name_only", 1)


async def test_slack_lines_follow_the_workspace_answer(world: World) -> None:
    world.counts = {"eng": {"source:general": {"chat": 7}}}
    for reason in ("slack_email_scope_missing", "slack_unreachable"):
        world.slack = docs.SlackResolution({"eng": ((), (docs.SlackMiss("general", reason),))})  # type: ignore[arg-type]
        out = await _preview(world)
        [u] = out.namespaces[0].unchecked
        assert (u.reason, u.documents) == (reason, 7)
        assert "ana@acme.com" not in u.hint


async def test_a_resolved_member_id_matches_slack_turns(world: World) -> None:
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U0123ABC",)),), ())}
    )
    world.counts = {"eng": {"source:general": {"chat": 1}}}
    world.docs = [
        Doc(
            "eng",
            "slack://T1/C1/1.0",
            "#design",
            [("ana", "", "U0123ABC")],
            [("ana", 0, "the new layout ships today")],
            kind="chat",
            sources=("general",),
        )
    ]
    out = await _preview(world)
    [block] = out.namespaces
    assert [r.member_ids for r in block.resolved] == [["U0123ABC"]]
    assert [(d.match_basis, d.turns) for d in block.documents] == [("slack_id", 1)]


# ============================================================
# Documents, holds, decisions, titles
# ============================================================


async def test_a_preview_lists_each_page_by_address_even_when_the_heads_arrive_reversed(
    world: World,
) -> None:
    world.docs = [_ana(uri="zoom://1/b"), _ana(uri="zoom://1/a")]
    out = await _preview(world)
    assert [d.source_uri for d in out.namespaces[0].documents] == ["zoom://1/a", "zoom://1/b"]


async def test_a_held_document_names_its_holds(world: World) -> None:
    world.docs = [_ana(sources=("Weekly", "Archive"))]
    world.holds = {"eng": HeldSet({"Archive": (8,)}, {"zoom://1/a": (7,)})}
    out = await _preview(world)
    [doc] = out.namespaces[0].documents
    assert (doc.on_hold, doc.hold_ids) == (True, ["H-7", "H-8"])
    assert [(h.source_uri, h.hold_ids) for h in out.namespaces[0].held] == [
        ("zoom://1/a", ["H-7", "H-8"])
    ]


async def test_a_deleted_head_under_a_source_hold_is_held_and_restorable(world: World) -> None:
    world.docs = [_ana(deleted=True, sources=("a", "b"))]
    world.holds = {"eng": HeldSet({"b": (3,)}, {})}
    out = await _preview(world)
    [doc] = out.namespaces[0].documents
    assert (doc.deleted, doc.deleted_at is not None, doc.hold_ids) == (True, True, ["H-3"])


async def test_unreadable_holds_refuse_the_preview(world: World) -> None:
    world.docs, world.holds_fail = [_ana()], True
    with pytest.raises(HoldsUnreadableError, match="legal holds"):
        await _preview(world)


async def test_unreadable_source_tags_of_a_page_refuse_the_preview(world: World) -> None:
    """The hold set reads, then a page's head tags do not: the same retryable refusal,
    never a held document listed as erasable."""
    world.docs, world.tags_fail = [_ana()], True
    world.holds = {"eng": HeldSet({"Weekly": (2,)}, {})}
    with pytest.raises(HoldsUnreadableError, match="legal holds"):
        await _preview(world)


async def test_a_tag_an_older_version_carried_does_not_hold_the_head(world: World) -> None:
    world.docs = [_ana(revision=2, sources=("a",), older_sources=("b",))]
    world.holds = {"eng": HeldSet({"b": (3,)}, {})}
    block = (await _preview(world)).namespaces[0]
    [doc] = block.documents
    assert (doc.on_hold, doc.hold_ids, block.held) == (False, [], [])


async def test_a_label_of_the_persons_email_matches_is_suggested(world: World) -> None:
    world.docs = [_ana()]
    world.labels = [docs.LabelCount("source:Weekly", "name:ana r.", 37, "zoom://1/a")]
    out = await _preview(
        world, identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana Ruiz"])
    )
    [s] = out.namespaces[0].name_suggestions
    assert (s.label, [(x.name, x.items) for x in s.sources]) == ("Ana R.", [("Weekly", 37)])
    assert s.sample_turn == "and the docs follow next week"


async def test_a_similar_label_of_an_unchecked_source_is_suggested(world: World) -> None:
    """Nothing matches by email; the Zoom source holds transcripts with no emails, and a
    label there spelled like the person's name is offered, with its count and words."""
    world.counts = {"eng": {"source:Weekly": {"no_emails": 3}}}
    world.docs = [
        Doc(
            ns="eng",
            uri="zoom://9/x",
            title="Customer call",
            participants=[("Ana Ruíz", "", "")],
            turns=[("Ana Ruíz", 0, "the renewal is signed")],
        )
    ]
    world.labels = [
        docs.LabelCount("source:Weekly", "name:ana ruíz", 3, "zoom://9/x"),
        docs.LabelCount("source:Weekly", "name:ben", 9, "zoom://9/x"),
    ]
    out = await _preview(
        world, identifiers=_ids(emails=["ana.ruiz@acme.com"], speaker_names=["Ana Ruiz"])
    )
    [block] = out.namespaces
    assert block.documents == []
    [s] = block.name_suggestions
    assert (s.label, [(x.name, x.items) for x in s.sources]) == ("Ana Ruíz", [("Weekly", 3)])
    assert s.sample_turn == "the renewal is signed"


async def test_an_unchecked_upload_is_asked_for_suggestions_by_its_empty_tag(
    world: World,
) -> None:
    world.counts = {"eng": {"": {"no_map": 2}}}
    world.labels = [docs.LabelCount("", "name:ana r.", 2, "zoom://9/x")]
    world.docs = [
        Doc("eng", "zoom://9/x", "Upload", [], [("Ana R.", -1, "hello")], sources=(), mapped=False)
    ]
    out = await _preview(world)
    [s] = out.namespaces[0].name_suggestions
    assert (s.label, [(x.name, x.items) for x in s.sources]) == ("Ana R.", [("", 2)])


async def test_a_label_sampled_where_it_only_attends_reads_as_listed(world: World) -> None:
    """The sampled document lists the label as a participant who never speaks: the
    suggestion keeps the list's spelling and has no sample turn."""
    quiet = Doc(
        ns="eng",
        uri="zoom://2/q",
        title="Design review",
        participants=[("Ana Ruiz", "ana@acme.com", ""), ("Ben", "ben@acme.com", "")],
        turns=[("Ben", 1, "the cache stays")],
    )
    world.docs = [_ana(), quiet]
    world.labels = [docs.LabelCount("source:Weekly", "name:ana ruiz", 2, "zoom://2/q")]
    [s] = (await _preview(world)).namespaces[0].name_suggestions
    assert (s.label, s.sample_turn, s.sources[0].items) == ("Ana Ruiz", "", 2)


async def test_a_selection_narrows_the_turns_and_changes_are_answered(world: World) -> None:
    world.docs = [_ana()]
    first = await _preview(world)
    [doc] = first.namespaces[0].documents
    world.docs = [
        replace(_ana(), revision=2, turns=[*_ana().turns, ("Ana Ruiz", 0, "one more thing")])
    ]
    again = await _preview(
        world,
        selection={"eng": {"zoom://1/a": ["Ana Ruiz"]}},
        earlier={"eng": {"zoom://1/a": doc.turn_sha256s}},
        earlier_revisions={"eng": {"zoom://1/a": 1}},
    )
    [doc2] = again.namespaces[0].documents
    assert (doc2.selected_names, doc2.turns) == (["Ana Ruiz"], 2)
    assert again.namespaces[0].changes == ["Weekly planning: 1 new turn by this person"]
    assert again.preview_sha256 != first.preview_sha256


async def test_a_name_added_later_is_selected_where_the_selection_does_not_name_the_document(
    world: World,
) -> None:
    """An email preview matches "Ana Ruiz" by her email; "Ana R." speaks without one. With
    "Ana R." added, a document the selection does not name selects it, and a narrowed one
    keeps only the names it names that match there."""
    world.docs = [
        Doc(
            ns="eng",
            uri=uri,
            title="Weekly planning",
            participants=[("Ana Ruiz", "ana@acme.com", "")],
            turns=[("Ana Ruiz", 0, "we ship on friday"), ("Ana R.", -1, "docs follow")],
        )
        for uri in ("zoom://1/a", "zoom://1/b")
    ]
    first = await _preview(world)
    assert [d.selected_names for d in first.namespaces[0].documents] == [["Ana Ruiz"]] * 2
    again = await _preview(
        world,
        identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana R."]),
        selection={"eng": {"zoom://1/b": ["Ana Ruiz", "Ana R.", "Nobody Here"]}},
    )
    a, b = again.namespaces[0].documents
    assert (a.selected_names, a.turns) == (["Ana Ruiz", "Ana R."], 2)
    assert (b.selected_names, b.turns) == (["Ana Ruiz", "Ana R."], 2)


async def test_a_turn_a_name_added_selects_in_a_moved_document_is_not_new(world: World) -> None:
    """The transcript moved to revision 2 and "Ana R." was added since: her turn there is
    old, so the change says it is selected, never that she spoke again."""
    world.docs = [
        Doc(
            ns="eng",
            uri="zoom://1/a",
            title="Weekly planning",
            participants=[("Ana Ruiz", "ana@acme.com", "")],
            turns=[("Ana Ruiz", 0, "we ship on friday"), ("Ana R.", -1, "docs follow")],
        )
    ]
    first = await _preview(world)
    [doc] = first.namespaces[0].documents
    world.docs = [replace(world.docs[0], revision=2)]
    again = await _preview(
        world,
        identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana R."]),
        earlier={"eng": {"zoom://1/a": doc.turn_sha256s}},
        earlier_revisions={"eng": {"zoom://1/a": 1}},
    )
    assert again.namespaces[0].changes == [
        "Weekly planning: 1 more turn of this person is selected"
    ]


async def test_a_document_left_out_then_selected_at_its_revision_has_no_change(
    world: World,
) -> None:
    world.docs = [_ana()]
    first = await _preview(world, selection={"eng": {"zoom://1/a": []}})
    [doc] = first.namespaces[0].documents
    assert doc.turn_sha256s == []
    again = await _preview(
        world,
        earlier={"eng": {"zoom://1/a": doc.turn_sha256s}},
        earlier_revisions={"eng": {"zoom://1/a": doc.revision}},
    )
    assert again.namespaces[0].documents[0].turns == 2
    assert again.namespaces[0].changes == []


async def test_an_empty_selection_lists_the_document_left_out(world: World) -> None:
    world.docs = [_ana()]
    out = await _preview(world, selection={"eng": {"zoom://1/a": []}})
    [doc] = out.namespaces[0].documents
    assert (doc.selected_names, doc.turns, doc.turn_sha256s) == ([], 0, [])
    assert doc.matched_names == ["Ana Ruiz", "Ana R."]


def _decision(
    memory_id: str,
    ns: str,
    *,
    quoting: bool,
    frozen_by: str = "",
    removals: tuple[str, ...] = (),
) -> FoundDecision:
    return FoundDecision(
        key=(ns, EXTRACTOR_AGENT, "-", "-", f"decision.{memory_id}"),
        memory_id=memory_id,
        outcome="ship on friday",
        source_uri="zoom://1/a",
        frozen_by=frozen_by,
        quoting=quoting,
        naming=not quoting,
        removals=removals,
    )


async def test_decisions_quoting_and_naming_are_listed_apart(world: World) -> None:
    world.docs = [_ana()]
    world.decisions = [
        _decision("m1", "eng", quoting=True, frozen_by="pinned"),
        _decision("m2", "eng", quoting=False),
    ]
    block = (await _preview(world)).namespaces[0]
    assert [(d.memory_id, d.frozen, d.frozen_by) for d in block.decisions_quoting] == [
        ("m1", True, "pinned")
    ]
    assert [d.memory_id for d in block.decisions_naming] == ["m2"]


async def test_a_copied_decision_names_its_class_so_its_outcome_is_fenced(world: World) -> None:
    """A decision copied from outside Loom names its class on the preview, quoting or
    naming the person, so the MCP fence wraps its outcome; any other decision names none."""
    from server.memory.domain.prompt_fence import fence_untrusted

    world.docs = [_ana()]
    world.decisions = [
        replace(_decision("m1", "eng", quoting=True), source_class="external"),
        replace(_decision("m2", "eng", quoting=False), source_class="imported"),
        _decision("m3", "eng", quoting=True),
    ]
    block = (await _preview(world)).namespaces[0]
    assert [(d.memory_id, d.source_class) for d in block.decisions_quoting] == [
        ("m1", "external"),
        ("m3", ""),
    ]
    assert [(d.memory_id, d.source_class) for d in block.decisions_naming] == [("m2", "imported")]
    answer = block.model_dump(mode="json")
    fenced, count = fence_untrusted(answer, "0123abcd")
    copied, written = fenced["decisions_quoting"]
    assert copied["outcome"].startswith("<<data outcome 0123abcd>>")
    assert fenced["decisions_naming"][0]["outcome"].startswith("<<data outcome 0123abcd>>")
    assert written == answer["decisions_quoting"][1] and count == 2


async def test_a_decision_found_by_its_people_fields_names_the_class_its_outcome_is_read_by(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision found by its people fields alone is listed with the outcome and the
    class `served_outcomes` answers for it, and one a page finds too is listed once, with
    its page's. Fails when the block lists a decision no page found without its class."""

    async def served_outcomes(org: str, keys: Any) -> dict[Any, tuple[str, str, str, Any]]:
        return {k: (k[4].removeprefix("decision."), "the outcome", "imported", ()) for k in keys}

    monkeypatch.setattr(speaker_decisions, "served_outcomes", served_outcomes)
    world.docs = [_ana()]
    paged = replace(_decision("m6", "eng", quoting=False), source_class="external")
    world.decisions = [paged]
    world.holding["eng"] = [("eng", "agent", "-", "-", "decision.m5"), paged.key]
    world.judged = {
        "decision.m5": Judged("naming", by_field=True, clear=True),
        "decision.m6": Judged("naming", by_field=True, clear=True),
    }
    block = (await _preview(world)).namespaces[0]
    assert [(d.memory_id, d.outcome, d.source_class) for d in block.decisions_naming] == [
        ("m5", "the outcome", "imported"),
        ("m6", "ship on friday", "external"),
    ]


@pytest.mark.parametrize("read", ["find_decisions", "served_outcomes"])
async def test_a_class_read_that_fails_fails_the_preview(
    world: World, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """A read of a decision's class that raises fails the preview with its error, a page's
    `find_decisions` and `served_outcomes` of a decision found by its people fields alike:
    no answer is served, and the record marks no namespace answered."""

    async def failing(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("the record read failed")

    monkeypatch.setattr(speaker_decisions, read, failing)
    monkeypatch.setattr(speaker_items, "WRITE_PAGE", 1)  # each row is written as it is added
    world.docs = [_ana()]
    world.decisions = [_decision("m1", "eng", quoting=True)]
    world.holding["eng"] = [("eng", "agent", "-", "-", "decision.m5")]
    with pytest.raises(RuntimeError, match="the record read failed"):
        await _preview(world)
    assert world.record and _rows(world, speaker_items.PREVIEW_NAMESPACE) == {}


async def test_each_decision_is_listed_once_by_its_judgement_over_its_versions(
    world: World,
) -> None:
    """Fails when a decision whose earlier versions alone quote the person is listed as one
    an erasure deletes, when a decision linked by its people fields loses `by_field`, or when
    a decision no version quotes or names is listed at all."""
    world.docs = [_ana()]
    world.decisions = [
        _decision("m1", "eng", quoting=True),
        _decision("m2", "eng", quoting=True),
        _decision("m3", "eng", quoting=False),
        _decision("m4", "eng", quoting=False),
    ]
    world.judged = {
        "decision.m2": Judged("scrub_only", scrub={"r1": (1,)}),
        "decision.m3": Judged("naming", by_field=True, clear=True),
        "decision.m4": Judged(""),
    }
    block = (await _preview(world)).namespaces[0]
    assert [(d.memory_id, d.scrub_only) for d in block.decisions_quoting] == [
        ("m1", False),
        ("m2", True),
    ]
    assert [(d.memory_id, d.by_field) for d in block.decisions_naming] == [("m3", True)]


async def test_another_writers_decision_is_listed_as_one_an_erasure_keeps(world: World) -> None:
    """Only the extractor's decisions are deleted whole: another writer's, judged quoting
    or naming, is listed as `kept`, so no count deletes it, and a quoting one is not
    `scrub_only`, since its current version still quotes the person. Fails when the
    preview counts as deleted a decision the confirmation keeps and changes, or tells a
    client that a kept decision's current version no longer quotes the person."""
    world.docs = [_ana()]
    written = replace(
        _decision("m1", "eng", quoting=True), key=("eng", "planner", "-", "-", "decision.m1")
    )
    world.decisions = [written, _decision("m2", "eng", quoting=True)]
    world.holding["eng"] = [
        ("eng", "planner", "-", "-", "decision.m3"),
        _decision("m4", "eng", quoting=False).key,
    ]
    world.judged = {
        "decision.m3": Judged("naming", by_field=True, clear=True),
        "decision.m4": Judged("naming", by_field=True, clear=True),
    }
    block = (await _preview(world)).namespaces[0]
    assert [(d.memory_id, d.scrub_only, d.kept) for d in block.decisions_quoting] == [
        ("m1", False, True),
        ("m2", False, False),
    ]
    assert [(d.memory_id, d.by_field, d.kept) for d in block.decisions_naming] == [
        ("m3", True, True),
        ("m4", True, False),
    ]


@pytest.mark.parametrize("documents", [True, False])
async def test_a_decision_its_people_fields_alone_name_is_listed_by_field(
    world: World, documents: bool
) -> None:
    """A stored record of the decision, of any status, holds the person's keys as its
    owner: no page finds it, and the block lists it among the naming decisions with
    `by_field` and records it, also a block no document of which names the person. Fails
    when a namespace the confirmation reads people fields in lists none, so the naming
    count leaves out a decision `include_naming_decisions` deletes."""
    world.docs = [_ana()] if documents else []
    owned = ("eng", "agent", "-", "-", "decision.m5")
    world.holding["eng"] = [owned]
    world.judged = {"decision.m5": Judged("naming", by_field=True, clear=True)}
    [block] = (await _preview(world)).namespaces
    assert bool(block.documents) is documents
    assert [(d.memory_id, d.by_field) for d in block.decisions_naming] == [("m5", True)]
    derived = _rows(world, speaker_items.PREVIEW_DERIVED)
    assert derived[("eng", speaker_items.key_text(owned))]["state"] == "listed"


@pytest.mark.parametrize("found_by", ["a page", "its people fields"])
async def test_a_decision_with_no_listed_outcome_is_listed_and_recorded(
    world: World, monkeypatch: pytest.MonkeyPatch, found_by: str
) -> None:
    """A decision found with an empty outcome, by a page of documents or by its people
    fields alone, is listed with an empty outcome and recorded as `listed`: a quoting
    one with its id, key, source and frozen mark, a naming one with its id and
    `by_field`. Fails when the block or the record leaves out a decision that has no
    outcome to list."""

    async def served_outcomes(org: str, keys: Any) -> dict[Any, tuple[str, str, str, Any]]:
        return {k: (k[4].removeprefix("decision."), "", "", ()) for k in keys}

    monkeypatch.setattr(speaker_decisions, "served_outcomes", served_outcomes)
    world.docs = [_ana()]
    if found_by == "a page":
        paged = replace(_decision("m1", "eng", quoting=True), outcome="")
        world.decisions = [paged]
        key = paged.key
    else:
        key = ("eng", "agent", "-", "-", "decision.m1")
        world.holding["eng"] = [key]
        world.judged = {"decision.m1": Judged("naming", by_field=True, clear=True)}
    block = (await _preview(world)).namespaces[0]
    quoting = [
        (d.memory_id, d.memory_key, d.source_uri, d.frozen, d.outcome)
        for d in block.decisions_quoting
    ]
    naming = [(d.memory_id, d.by_field, d.outcome) for d in block.decisions_naming]
    if found_by == "a page":
        assert quoting == [("m1", "decision.m1", "zoom://1/a", False, "")] and naming == []
    else:
        assert naming == [("m1", True, "")] and quoting == []
    derived = _rows(world, speaker_items.PREVIEW_DERIVED)
    assert derived[("eng", speaker_items.key_text(key))]["state"] == "listed"


async def test_a_decision_naming_on_one_page_and_quoting_on_a_later_one_is_quoting_only(
    world: World,
) -> None:
    world.docs = [_ana(uri=f"zoom://1/{i:02d}") for i in range(sp.PAGE + 1)]
    naming = replace(_decision("m1", "eng", quoting=False), source_uri="zoom://1/00")
    quoting = replace(_decision("m1", "eng", quoting=True), source_uri=f"zoom://1/{sp.PAGE:02d}")
    world.decisions = [naming, quoting]
    block = (await _preview(world)).namespaces[0]
    assert [d.memory_id for d in block.decisions_quoting] == ["m1"]
    assert block.decisions_naming == []


async def test_a_decision_with_no_record_version_is_listed_as_its_pages_judged_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over a decision no record version holds, the real `judge_keys` answers nothing to
    list: the pages' judgement lists it, quoting when any page found it quoting, also
    after a page that found it naming."""

    async def no_versions(*_a: Any, **_kw: Any) -> dict[str, Any]:
        return {}

    async def none_held(*_a: Any, **_kw: Any) -> set[str]:
        return set()

    monkeypatch.setattr(speaker_decisions, "judge_keys", JUDGE_KEYS)
    monkeypatch.setattr(speaker_decisions.decision_versions_read, "versions", no_versions)
    monkeypatch.setattr(speaker_decisions.purge_store, "holding_of", none_held)
    world.docs = [_ana(uri=f"zoom://1/{i:02d}") for i in range(sp.PAGE + 1)]
    first, last = "zoom://1/00", f"zoom://1/{sp.PAGE:02d}"
    world.decisions = [
        replace(_decision("m1", "eng", quoting=False), versioned=False, source_uri=first),
        replace(_decision("m1", "eng", quoting=True), versioned=False, source_uri=last),
        replace(_decision("m2", "eng", quoting=False), versioned=False, source_uri=first),
    ]
    block = (await _preview(world)).namespaces[0]
    assert [d.memory_id for d in block.decisions_quoting] == ["m1"]
    assert [d.memory_id for d in block.decisions_naming] == ["m2"]


async def test_a_decision_outside_the_callers_namespaces_is_only_counted(world: World) -> None:
    world.docs = [_ana()]
    world.decisions = [_decision("m9", "repo", quoting=True)]
    block = (await _preview(world)).namespaces[0]
    assert (block.decisions_quoting, block.decisions_outside_scope) == ([], 1)
    assert "decision.m9" not in block.model_dump_json()
    world.admin_of = {"eng", "repo"}
    listed = (await _preview(world)).namespaces[0]
    assert [d.memory_id for d in listed.decisions_quoting] == ["m9"]


REMOVAL = "b#1:everyone"  # a removal entry of namespace `b`, which the caller may not hold
HIDDEN_ID = "made-up-decision"
HIDDEN_OUTCOME = "a made-up outcome"


def _label_loader(
    monkeypatch: pytest.MonkeyPatch, **scope: Any
) -> list[tuple[tuple[str, ...] | None, Rows]]:
    """A label scope loader that answers `LabelScope(targets=targets, **scope)` in place
    of the request's: the targets and the per-item mode of each load it was asked."""
    asked: list[tuple[tuple[str, ...] | None, Rows]] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        asked.append((targets, label_scope.request_mode()))
        return LabelScope(targets=targets, **scope)

    monkeypatch.setattr(label_scope, "_loader", load)
    return asked


def _under_a_removal(
    world: World, monkeypatch: pytest.MonkeyPatch, found_by: str
) -> tuple[Any, str, list[str]]:
    """A decision of `eng` whose row carries REMOVAL, found as `found_by` says: its key,
    and the basis and source keys its row of the record holds."""
    world.docs = [_ana()]
    if found_by == "its people fields":
        key = ("eng", "agent", "-", "-", f"decision.{HIDDEN_ID}")

        async def served_outcomes(org: str, keys: Any) -> dict[Any, tuple[str, str, str, Any]]:
            return {
                k: (k[4].removeprefix("decision."), HIDDEN_OUTCOME, "", (REMOVAL,)) for k in keys
            }

        monkeypatch.setattr(speaker_decisions, "served_outcomes", served_outcomes)
        world.holding["eng"] = [key]
        world.judged = {f"decision.{HIDDEN_ID}": Judged("naming", by_field=True, clear=True)}
        return key, "names", []
    quoting = found_by == "a quoting page"
    found = replace(
        _decision(HIDDEN_ID, "eng", quoting=quoting, removals=(REMOVAL,)), outcome=HIDDEN_OUTCOME
    )
    world.decisions = [found]
    return found.key, "quotes" if quoting else "names", ["zoom://1/a"]


def _decision_fields(block: Any) -> tuple[list[str], list[str], int, int]:
    return (
        [d.memory_id for d in block.decisions_quoting],
        [d.memory_id for d in block.decisions_naming],
        block.decisions_more,
        block.decisions_outside_scope,
    )


@pytest.mark.parametrize("found_by", ["a quoting page", "a naming page", "its people fields"])
async def test_a_decision_the_callers_label_scope_leaves_out_is_only_counted(
    world: World, monkeypatch: pytest.MonkeyPatch, found_by: str
) -> None:
    """A decision in a namespace the caller administers, whose row carries a removal entry
    the caller's label scope of that namespace leaves out, is in neither list: the block
    counts it in `decisions_more`, which sets `truncated`, nothing of it is in the answer,
    and the record keeps its row in the state `hidden` with its basis and source keys. The
    scope is read under a `none` ceiling."""
    asked = _label_loader(monkeypatch, unheld={"eng": (REMOVAL,)})
    key, basis, source_keys = _under_a_removal(world, monkeypatch, found_by)
    out = await _preview(world)
    [block] = out.namespaces
    assert _decision_fields(block) == ([], [], 1, 0)
    assert out.truncated is True
    answer = out.model_dump_json()
    assert HIDDEN_ID not in answer and HIDDEN_OUTCOME not in answer
    row = _rows(world, speaker_items.PREVIEW_DERIVED)[("eng", speaker_items.key_text(key))]
    assert (row["state"], row["basis"], row["namespace"], row["source_keys"]) == (
        "hidden",
        basis,
        "eng",
        source_keys,
    )
    assert asked == [(("eng",), Rows.NONE)]


@pytest.mark.parametrize("loader", ["holds the entry", "none installed"])
@pytest.mark.parametrize("found_by", ["a quoting page", "its people fields"])
async def test_a_decision_under_a_removal_its_caller_holds_is_listed(
    world: World, monkeypatch: pytest.MonkeyPatch, found_by: str, loader: str
) -> None:
    """The same decision is listed with its outcome, and recorded `listed`, for a caller
    whose label scope holds the entry its row carries, and under the plain filter a call
    with no caller reads by: `decisions_more` is 0 and `truncated` false."""
    if loader == "holds the entry":
        _label_loader(monkeypatch, lapsed_held={"eng": (REMOVAL,)})
    else:
        monkeypatch.setattr(label_scope, "_loader", None)
    key, _basis, _source_keys = _under_a_removal(world, monkeypatch, found_by)
    out = await _preview(world)
    [block] = out.namespaces
    listed = [*block.decisions_quoting, *block.decisions_naming]
    assert [(d.memory_id, d.outcome) for d in listed] == [(HIDDEN_ID, HIDDEN_OUTCOME)]
    assert (block.decisions_more, out.truncated) == (0, False)
    row = _rows(world, speaker_items.PREVIEW_DERIVED)[("eng", speaker_items.key_text(key))]
    assert row["state"] == "listed"


async def test_a_decision_carrying_a_removal_is_counted_while_the_removals_are_unread(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the org's removals are unread, a decision whose row carries an entry the
    request does not hold is counted, not listed, and one whose row carries none is
    listed."""
    _label_loader(monkeypatch, summary_unread=True)
    world.docs = [_ana()]
    world.decisions = [
        _decision(HIDDEN_ID, "eng", quoting=True, removals=(REMOVAL,)),
        _decision("m2", "eng", quoting=True),
    ]
    out = await _preview(world)
    assert _decision_fields(out.namespaces[0]) == (["m2"], [], 1, 0)
    assert HIDDEN_ID not in out.model_dump_json()


async def test_the_label_scope_is_read_once_a_namespace_and_for_none_the_caller_does_not_administer(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One block with two decisions in `eng` and one in `repo`, which the caller does not
    administer, reads the label scope of `eng` once, under a `none` ceiling, and none of
    `repo`: the third is counted outside before any label read. A block that finds no
    decision reads no scope."""
    asked = _label_loader(monkeypatch)
    world.docs = [_ana()]
    world.decisions = [
        _decision("m1", "eng", quoting=True),
        _decision("m2", "eng", quoting=False),
        _decision("m9", "repo", quoting=True),
    ]
    block = (await _preview(world)).namespaces[0]
    assert _decision_fields(block) == (["m1"], ["m2"], 0, 1)
    assert asked == [(("eng",), Rows.NONE)]
    asked.clear()
    world.decisions = []
    assert _decision_fields((await _preview(world)).namespaces[0]) == ([], [], 0, 0)
    assert asked == []


@pytest.mark.parametrize("hidden", [False, True])
async def test_a_title_leaves_out_a_decision_the_erasure_purges_whether_or_not_it_is_listed(
    world: World, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """A title's `decisions_citing` leaves out the decision an erasure deletes, the
    extractor's whose current version quotes the person, whether the block lists it or
    the caller's label scope leaves its row out; a decision the erasure keeps is not left
    out."""
    excluded: list[set[str]] = []

    async def citing_counts(org: str, ns: str, uris: Any, *, excluding: Any) -> dict[str, int]:
        excluded.append(set(excluding))
        return {}

    monkeypatch.setattr(speaker_decisions, "citing_counts", citing_counts)
    _label_loader(monkeypatch, unheld={"eng": (REMOVAL,)} if hidden else {})
    world.docs = [_ana()]
    kept = replace(
        _decision("m2", "eng", quoting=True), key=("eng", "planner", "-", "-", "decision.m2")
    )
    world.decisions = [_decision(HIDDEN_ID, "eng", quoting=True, removals=(REMOVAL,)), kept]
    block = (await _preview(world)).namespaces[0]
    assert [d.memory_id for d in block.decisions_quoting] == (
        ["m2"] if hidden else ["m2", HIDDEN_ID]
    )
    assert excluded == [{HIDDEN_ID}]


@pytest.mark.parametrize("found", [True, False])
async def test_the_store_figures_are_held_under_the_scope_the_label_test_takes(
    world: World, monkeypatch: pytest.MonkeyPatch, found: bool
) -> None:
    """In an org whose check before the first read holds nothing back, a preview that
    judges a decision of `eng` under a scope that reads a label column holds the
    request's store figures back, and one that finds no decision takes no scope and
    keeps them."""
    monkeypatch.setattr(label_scope, "_labels_possible", None)
    _label_loader(monkeypatch, unheld={"eng": (REMOVAL,)})
    world.docs = [_ana()]
    world.decisions = [_decision("m1", "eng", quoting=True)] if found else []
    with request_work.bind(request_work.RequestWork()):
        block = (await _preview(world)).namespaces[0]
        assert [d.memory_id for d in block.decisions_quoting] == (["m1"] if found else [])
        assert request_work.store_parts_withheld() is found


async def test_a_label_scope_that_cannot_be_read_fails_the_preview(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A label scope whose load raises fails the preview with its error: no answer is
    served, and the record marks no namespace answered."""

    async def failing(org: str, targets: Any) -> LabelScope:
        raise RuntimeError("the label state read failed")

    monkeypatch.setattr(label_scope, "_loader", failing)
    monkeypatch.setattr(speaker_items, "WRITE_PAGE", 1)  # each row is written as it is added
    world.docs = [_ana()]
    world.decisions = [_decision("m1", "eng", quoting=True)]
    with pytest.raises(RuntimeError, match="the label state read failed"):
        await _preview(world)
    assert world.record and _rows(world, speaker_items.PREVIEW_NAMESPACE) == {}


async def test_titles_that_name_the_person_are_listed_and_slack_keeps_its_own(world: World) -> None:
    world.titles = {
        "eng": [
            docs.TitleHit("zoom://1/x", "Interview: Ana Ruiz", "", ("source:Weekly",), "{}"),
            docs.TitleHit(
                "slack://T1/C9",
                "ana-ruiz-onboarding",
                "",
                (),
                json.dumps({"source_item_type": "slack_thread"}),
            ),
            docs.TitleHit("zoom://1/y", "Analytics review", "", (), "{}"),
        ]
    }
    out = await _preview(world, identifiers=_ids(speaker_names=["Ana Ruiz"]))
    titles = out.namespaces[0].titles_naming
    assert [(t.source_uri, t.matched_text, t.can_retitle) for t in titles] == [
        ("slack://T1/C9", "ana-ruiz", False),
        ("zoom://1/x", "Ana Ruiz", True),
    ]


async def test_identical_calls_hash_alike(world: World) -> None:
    world.docs = [_ana(), _ana(uri="zoom://1/b")]
    assert (await _preview(world)).preview_sha256 == (await _preview(world)).preview_sha256


async def test_past_1000_matches_the_rest_are_counted(world: World) -> None:
    world.docs = [_ana(uri=f"zoom://1/{i:04d}") for i in range(1001)]
    out = await _preview(world)
    assert len(out.namespaces[0].documents) == 1000
    assert out.namespaces[0].documents_more == 1
    assert out.truncated


async def test_every_match_past_the_cap_is_counted_not_only_the_one_read(world: World) -> None:
    world.docs = [_ana(uri=f"zoom://1/{i:04d}") for i in range(1005)]
    world.docs += [_ana(uri=f"zoom://2/{i:04d}", deleted=True) for i in range(3)]
    out = await _preview(world)
    assert len(out.namespaces[0].documents) == 1003
    assert out.namespaces[0].documents_more == 5
    assert ("S1c", "eng") in world.reads


async def test_heads_deleted_between_the_list_and_its_count_leave_no_negative_count(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1 read 1,001 heads; by S1c most were deleted, so the count is lower than the read:
    documents_more counts the one head read past the cap, never a negative number."""
    world.docs = [_ana(uri=f"zoom://1/{i:04d}") for i in range(1001)]

    async def candidate_count(org: str, ns: str, keys: Any, *, deleted: bool) -> int:
        return 0 if deleted else 3

    monkeypatch.setattr(docs, "candidate_count", candidate_count)
    out = await _preview(world)
    assert out.namespaces[0].documents_more == 1


async def test_a_list_under_the_cap_is_not_counted_again(world: World) -> None:
    world.docs = [_ana()]
    await _preview(world)
    assert not [r for r in world.reads if r[0] == "S1c"]


async def test_a_head_clickhouse_is_still_owed_is_listed_at_its_revision(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = replace(_ana(), revision=3)
    world.docs = [doc]
    world.owed = {"eng": [docs.OwedHead("zoom://1/a", 3, False, doc.keys())]}

    async def nothing(org: str, ns: str, keys: Any, *, limit: int) -> list[str]:
        return []  # ClickHouse holds revision 2, whose map does not name her

    monkeypatch.setattr(docs, "candidate_uris", nothing)
    out = await _preview(world)
    [listed] = out.namespaces[0].documents
    assert (listed.revision, listed.deleted) == (3, False)


async def test_an_owed_tombstone_is_listed_deleted(world: World) -> None:
    doc = replace(_ana(), revision=3, deleted=True)
    world.docs = [doc]
    world.owed = {"eng": [docs.OwedHead("zoom://1/a", 3, True, doc.keys())]}
    [listed] = (await _preview(world)).namespaces[0].documents
    assert listed.deleted


async def test_an_owed_head_without_the_persons_keys_is_not_listed(world: World) -> None:
    world.docs = [_ana()]
    world.owed = {"eng": [docs.OwedHead("zoom://1/z", 3, False, ("email:ben@acme.com",))]}
    out = await _preview(world)
    assert [d.source_uri for d in out.namespaces[0].documents] == ["zoom://1/a"]


async def test_past_1000_owed_heads_the_namespace_is_unchecked(world: World) -> None:
    world.docs = [_ana()]
    world.owed_too_many = {"eng"}
    out = await _preview(world)
    assert (out.namespaces, out.unchecked_namespaces, out.truncated) == ([], ["eng"], True)
    assert not [r for r in world.reads if r[0] == "page"]


async def test_a_namespace_with_no_match_reads_no_document(world: World) -> None:
    """Nor does an earlier answer that names it with no document make it a full block."""
    world.discussion = ["eng", "ops"]
    world.docs = [_ana("eng")]
    world.reads.clear()
    await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["*"],
        selection={"ops": {}},
        earlier={"eng": {"zoom://1/a": []}, "ops": {}},
        earlier_revisions={"eng": {"zoom://1/a": 1}, "ops": {}},
    )
    assert ("S1", "eng") in world.reads
    assert not [r for r in world.reads if r[1] == "ops"]


async def test_namespaces_left_at_the_deadline_are_unchecked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.discussion = [f"ns{i}" for i in range(5)]
    # The deadline, then one reading a block: two blocks start before it passes.
    ticks = iter([0.0, 0.0, 0.0])
    monkeypatch.setattr(sp, "PREVIEW_CONCURRENCY", 1)
    out = await sp.speaker_preview(_input(["*"]), caller=ORG_ADMIN, clock=lambda: next(ticks, 99.0))
    assert [b.namespace for b in out.namespaces] == ["ns0", "ns1"]
    assert out.unchecked_namespaces == ["ns2", "ns3", "ns4"]
    assert out.truncated and out.leads_with_unchecked


async def test_a_namespace_whose_mirror_copies_were_not_counted_is_unchecked(
    world: World,
) -> None:
    """Fails when a namespace whose mirror is past those whose copies one preview counts
    is searched with a mirror line that may leave copies out, or dropped from the answer
    instead of named unchecked."""
    world.discussion, world.docs = ["eng", "ops"], [_ana(), _ana(ns="ops")]
    world.sources = docs.SpeakerSources(ORG, (), {}, frozenset(), uncounted=frozenset({"ops"}))
    out = await sp.speaker_preview(_input(["*"]), caller=ORG_ADMIN)
    assert [b.namespace for b in out.namespaces] == ["eng"]
    assert out.unchecked_namespaces == ["ops"]
    assert out.truncated


async def test_the_deadline_counts_from_the_calls_start(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the deadline is taken after S0: a namespace list that took it whole
    would leave the blocks another PREVIEW_DEADLINE_S, past the one the call states."""
    world.discussion, world.docs = ["eng"], [_ana()]
    now = [0.0]
    listed = docs.discussion_namespaces

    async def slow_s0(*args: Any, **kw: Any) -> list[str]:
        now[0] += sp.PREVIEW_DEADLINE_S + 1
        return await listed(*args, **kw)

    monkeypatch.setattr(docs, "discussion_namespaces", slow_s0)
    out = await sp.speaker_preview(_input(["*"]), caller=ORG_ADMIN, clock=lambda: now[0])
    assert (out.namespaces, out.unchecked_namespaces) == ([], ["eng"])


async def test_namespace_blocks_run_at_most_four_at_once(world: World) -> None:
    world.discussion = [f"ns{i}" for i in range(9)]
    world.docs = [_ana(f"ns{i}") for i in range(9)]
    await _preview(world, caller=ORG_ADMIN, namespaces=["*"])
    assert 1 <= world.most_active <= sp.PREVIEW_CONCURRENCY


# ============================================================
# The preview record
# ============================================================


def _rows(world: World, kind: str) -> dict[tuple[str, str], dict[str, Any]]:
    """(namespace, key) -> value of the record's rows of `kind`."""
    return {
        (ns, key): json.loads(value or "{}")
        for (_id, k, ns, key), value in world.record.items()
        if k == kind
    }


async def test_the_record_keeps_addresses_and_hashes_under_the_answers_id(world: World) -> None:
    world.docs = [_ana()]
    out = await _preview(world)
    assert {key[0] for key in world.record} == {out.preview_id}
    assert list(_rows(world, speaker_items.PREVIEW_NAMESPACE)) == [("eng", "")]
    [doc] = out.namespaces[0].documents
    value = _rows(world, speaker_items.PREVIEW_DOC)[("eng", "zoom://1/a")]
    assert set(value) == {"rev", "deleted", "held", "matched", "turns"}
    assert (value["rev"], value["deleted"], value["held"]) == (1, False, False)
    assert value["matched"] == sorted(sm.label_hash(ORG, n) for n in doc.matched_names)
    assert [t["hash"] for t in value["turns"]] == doc.turn_sha256s
    # Each turn's identity is a short hash, never the link or time it is made from.
    assert all(len(t["id"]) in (0, sm.IDENTITY_CHARS) for t in value["turns"])
    # The run hashes are a row of their own, which a confirmation reads only for a passage
    # gone from its document: every run of the person's words, each turn's by index.
    said = [w for s, _r, w in _ana().turns if s.startswith("Ana")]
    runs = _rows(world, speaker_items.PREVIEW_RUNS)[("eng", "zoom://1/a")]
    assert runs["runs"] == sorted(sm.quote_run_hashes(ORG, sm.quote_runs(said)))
    assert set(runs["by_turn"]) <= set(doc.turn_sha256s)
    assert {runs["runs"][i] for picks in runs["by_turn"].values() for i in picks} == set(
        runs["runs"]
    )
    dumped = json.dumps(list(world.record.values()))
    assert "ana" not in dumped.lower() and "billing" not in dumped and "@" not in dumped


async def test_the_answers_hash_is_the_records_with_every_matched_name(world: World) -> None:
    world.docs = [_ana(), _ana(uri="zoom://1/b")]
    out = await _preview(world)
    docs_ = _rows(world, speaker_items.PREVIEW_DOC)
    part = sm.preview_namespace_sha256(
        {uri: v["matched"] for (_ns, uri), v in docs_.items()},
        {uri: [t["hash"] for t in v["turns"]] for (_ns, uri), v in docs_.items()},
    )
    assert out.preview_sha256 == sm.preview_sha256({"eng": part})


# Fails when a block holds its documents' rows, run hashes included, until it ends.
async def test_each_page_hands_its_rows_to_the_writer_before_the_next_page_loads(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(speaker_items, "WRITE_PAGE", 1)
    world.docs = [_ana(uri=f"zoom://1/{i:02d}") for i in range(sp.PAGE + 1)]
    await _preview(world)
    events = [e for e in world.reads if e[0] in ("page", "write")]
    first_write = events.index(("write", speaker_items.PREVIEW_DOC))
    assert events.index(("page", "eng")) < first_write < len(events) - 1
    assert ("page", "eng") in events[first_write:]
    assert len(_rows(world, speaker_items.PREVIEW_DOC)) == sp.PAGE + 1


async def test_a_namespace_answered_with_nothing_listed_keeps_its_marker(world: World) -> None:
    out = await _preview(world)
    assert out.namespaces[0].documents == []
    assert sorted(k[1:] for k in world.record) == [
        (speaker_items.PREVIEW_NAMESPACE, "eng", ""),
        (speaker_items.PREVIEW_PERSON, "", ""),
        (speaker_items.PREVIEW_PERSON_KEYS, "", ""),
    ]


async def test_a_namespace_left_unchecked_writes_only_the_person_rows(world: World) -> None:
    world.docs = [_ana()]
    world.owed_too_many = {"eng"}
    out = await _preview(world)
    assert out.unchecked_namespaces == ["eng"]
    assert sorted(k[1:] for k in world.record) == [
        (speaker_items.PREVIEW_PERSON, "", ""),
        (speaker_items.PREVIEW_PERSON_KEYS, "", ""),
    ]


async def test_the_record_keeps_every_decision_listed_past_its_cap_hidden_or_outside(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record holds one row for each decision the block found, in the state the
    answer gives it: listed, past the cap of its list, hidden by the caller's label scope,
    or outside the caller's namespaces. `decisions_more` counts the two the caller
    administers that are not listed, and sets `truncated`."""
    monkeypatch.setattr(sp, "MAX_DECISIONS_LISTED", 1)
    _label_loader(monkeypatch, unheld={"eng": (REMOVAL,)})
    world.docs = [_ana()]
    world.decisions = [
        _decision("m1", "eng", quoting=True),
        _decision("m2", "eng", quoting=True),
        _decision("m3", "eng", quoting=True, removals=(REMOVAL,)),
        _decision("m9", "repo", quoting=False),
    ]
    out = await _preview(world)
    block = out.namespaces[0]
    assert [d.memory_id for d in block.decisions_quoting] == ["m1"]
    assert (block.decisions_more, block.decisions_outside_scope, out.truncated) == (2, 1, True)
    derived = _rows(world, speaker_items.PREVIEW_DERIVED)
    states = {key: (v["state"], v["basis"], v["namespace"]) for (_ns, key), v in derived.items()}
    assert states == {
        speaker_items.key_text(("eng", EXTRACTOR_AGENT, "-", "-", "decision.m1")): (
            "listed",
            "quotes",
            "eng",
        ),
        speaker_items.key_text(("eng", EXTRACTOR_AGENT, "-", "-", "decision.m2")): (
            "past_cap",
            "quotes",
            "eng",
        ),
        speaker_items.key_text(("eng", EXTRACTOR_AGENT, "-", "-", "decision.m3")): (
            "hidden",
            "quotes",
            "eng",
        ),
        speaker_items.key_text(("repo", EXTRACTOR_AGENT, "-", "-", "decision.m9")): (
            "outside",
            "names",
            "repo",
        ),
    }
    assert {tuple(v["source_keys"]) for v in derived.values()} == {("zoom://1/a",)}


def test_quote_run_hashes_are_keyed_by_the_org_and_keep_no_word() -> None:
    runs = sm.quote_runs(["we ship the billing change on friday after the review"])
    mine = sm.quote_run_hashes(ORG, runs)
    assert len(mine) == len(runs) and mine == sm.quote_run_hashes(ORG, sorted(runs))
    assert not mine & sm.quote_run_hashes("globex", runs)
    assert not any("billing" in h for h in mine)
    assert sm.quote_run_hashes(ORG, sm.quote_runs(["too short"])) == frozenset()


# ============================================================
# The audit row
# ============================================================


async def test_the_audit_subject_holds_counts_and_hashes_only(world: World) -> None:
    world.docs = [_ana()]
    request = _input(identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana Ruiz"]))
    out = await sp.speaker_preview(request, caller=NS_ADMIN)
    subject = sp.preview_audit_subject(request, out.model_dump())
    assert subject["identifiers"] == {
        "emails": 1,
        "slack_user_ids": 0,
        "speaker_names": 1,
        "upstream_ids": 0,
    }
    assert subject["documents"] == 1
    assert subject["preview_sha256"] == out.preview_sha256
    assert person_hash(ORG, "email", "ana@acme.com") in subject["person_sha256"]
    dumped = json.dumps(subject)
    assert "@" not in dumped and "Ana" not in dumped and "ana" not in dumped
    assert sp.preview_audit_namespace(request, out) == "eng"
    assert sp.preview_audit_namespace(_input(["*"]), out) == "-"
