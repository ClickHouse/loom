"""The links and facets a worker's row declares, as a derive of its copy states them
under its source's profile, through the registered contributors and the write's checks.
A defect these fail on: a declared link no derive writes, one written under another
asserter, written again when nothing changed, or trusted past its relation's class; a
link of an unknown relation, a mistyped attribute or a target that is no address stored;
a declared facet value of no rule, or one its rule's type cannot read, stored or not
counted, or left out of the put's answer; a copy whose source has no profile, or
`link_edges` off, that derives any; and a worker source's profile that takes a rule no
put of its copies runs."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectOutput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import item_links_write, source_profile
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import sources as source_ops
from server.knowledge.app.source_profile import ProfileAnswer
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.assigned_source import assigned_uri
from server.knowledge.domain.declared_links import ENTRY_LINKS_ASSERTER, entry_links
from server.knowledge.domain.item_links import Contributor, WriteCounts
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import NAMESPACE_ACCESS, KnowledgeSource, WorkerSourceHistory
from tests.unit.test_item_links_write import NS, SID, Store, doc, stored
from tests.unit.test_item_links_write import links as links  # the fixture

COPY = assigned_uri(SID, "row-1")
TARGET = "https://wiki.example.com/runbook"
PRIORITY = {
    "id": "priority",
    "field": "priority",
    "type": "enum",
    "values": ["high", "low"],
    "rule": {"kind": "field", "path": "priority"},
}
POINTS = {
    "id": "points",
    "field": "points",
    "type": "number",
    "rule": {"kind": "field", "path": "points"},
}


def _profile(**keys: Any) -> SourceProfile:
    return SourceProfile.model_validate(keys)


def _store_profile(store: Store, p: SourceProfile) -> None:
    """`p` as the stored profile of the worker source `helper`, at version 1."""
    store.registered[(NS, "helper")] = SID
    store.profiles = [
        {
            "namespace": NS,
            "source_name": "helper",
            "source_id": SID,
            "kind": kind,
            "rule_id": rule_id,
            "value": json.dumps(value),
            "version": 1,
        }
        for kind, rule_id, value in profiles.encode(p, 1, extra={})
    ]


async def _derive(
    links: Store, p: SourceProfile | None, *, declared: list[Any], facets: Any = None
) -> dict[str, Any]:
    """The copy's derivation record once its row, declaring `declared` and `facets`, is
    written under the stored profile `p` (None: none stored)."""
    if p is not None:
        _store_profile(links, p)
    metadata: dict[str, Any] = {"entry_links": declared}
    if facets is not None:
        metadata["entry_facets"] = facets
    row = doc(COPY, tags=("source:helper",)).model_copy(update={"metadata": json.dumps(metadata)})
    await item_links_write.on_wave([stored(row)])
    record = links.record(COPY)
    assert record is not None
    return record


def _link(relation: str = "references", target: str = TARGET, **attributes: str) -> Any:
    return {"relation": relation, "target": target, "attributes": attributes}


def test_the_registry_runs_the_declared_links_and_owns_their_asserter() -> None:
    assert (
        Contributor("links", (ENTRY_LINKS_ASSERTER,), entry_links) in item_links_write._CONTRIBUTORS
    )
    assert ENTRY_LINKS_ASSERTER == "field:links"
    assert ENTRY_LINKS_ASSERTER in item_links_write.owned_classes()


async def test_a_declared_link_is_written_once_under_its_asserter(links: Store) -> None:
    record = await _derive(links, _profile(), declared=[_link()])
    live = links.live(COPY)
    assert list(live) == [(ENTRY_LINKS_ASSERTER, "references", TARGET)]
    assert (live[ENTRY_LINKS_ASSERTER, "references", TARGET]["authority"], record["state"]) == (
        "lead",
        "current",
    )
    mark = links.mark()
    await _derive(links, None, declared=[_link()])
    assert "links" not in links.since(mark)


@pytest.mark.parametrize(
    ("relation", "trusted", "authority"),
    [("references", False, "lead"), ("references", True, "strong"), ("mentions", True, "lead")],
    ids=["untrusted", "trusted", "lead-class relation"],
)
async def test_a_trust_entry_for_the_rows_links_makes_them_strong_where_the_relation_lets(
    links: Store, relation: str, trusted: bool, authority: str
) -> None:
    trust = [{"id": "rows", "rule": "entry", "field": "links"}] if trusted else []
    await _derive(links, _profile(trust=trust), declared=[_link(relation)])
    (row,) = links.live(COPY).values()
    assert (row["authority"], row["authority_rule"]) == (
        authority,
        "rows" if authority == "strong" else "",
    )


async def test_a_copy_derives_no_declared_link_with_link_edges_off_or_no_profile(
    links: Store,
) -> None:
    await _derive(links, None, declared=[_link()])
    assert links.live(COPY) == {}
    await _derive(links, _profile(link_edges=False), declared=[_link()])
    assert links.live(COPY) == {}


@pytest.mark.parametrize(
    ("declared", "reason"),
    [
        (_link("no_such"), "relation_unknown"),
        (_link("tracks", weight="heavy"), "attribute_type"),
        (_link(target="entity:/nothing"), "address_invalid"),
        (_link(target="mailto:ada@example.com"), "contact_dropped"),
        ({"relation": "references"}, "field_value"),
    ],
)
async def test_a_declared_link_the_write_refuses_is_counted_and_not_stored(
    links: Store, declared: Any, reason: str
) -> None:
    record = await _derive(links, _profile(), declared=[declared, _link()])
    assert list(links.live(COPY)) == [(ENTRY_LINKS_ASSERTER, "references", TARGET)]
    assert record["counts"][reason] == 1


async def test_declared_facets_are_read_by_the_rule_of_their_id(links: Store) -> None:
    """A value is typed by its rule, one the type cannot read is dropped and counted, and
    a field no rule's id names is counted per value and stored nowhere."""
    facets = {"priority": ["High", "urgent!"], "points": ["3", "many"], "team": ["core", "ops"]}
    p = _profile(facets=[PRIORITY, POINTS])
    record = await _derive(links, p, declared=[], facets=facets)
    assert links.live_facet_values(COPY) == {"points": ["3"], "priority": ["high"]}
    assert record["facets_dropped"] == 2
    assert record["counts"]["facet:undeclared"] == 2


async def test_declared_facets_of_a_copy_with_no_profile_are_undeclared(links: Store) -> None:
    record = await _derive(links, None, declared=[], facets={"priority": ["high"]})
    assert links.live_facet_values(COPY) == {}
    assert record["counts"]["facet:undeclared"] == 1


async def test_what_a_copys_derive_did_not_store_reaches_its_puts_answer(links: Store) -> None:
    """Fails when a put's answer leaves out a link the registry refused, one the write
    found invalid, a facet value its rule dropped or one of a field no rule's id names:
    the worker adds them to its turn's counts, which the source's sync block shows. An
    upload no write derived counts what its copy does not keep alone."""
    owners: dict[str, WriteCounts] = {}
    declared = [_link("no_such"), _link("tracks", weight="heavy"), _link()]
    facets = {"priority": ["high", "urgent!"], "team": ["core"]}
    with item_links_write.counts_into(owners):
        await _derive(links, _profile(facets=[PRIORITY]), declared=declared, facets=facets)
    assert turns.upload_counts(1, 2, owners[COPY]) == {
        "links_invalid": 2,
        "facets_invalid": 2,
        "links_refused": {"relation_unknown": 1},
        "facets_dropped": 2,
    }
    assert turns.upload_counts(1, 2, None) == {"links_invalid": 1, "facets_invalid": 2}


# ---- the profile of an assigned source ----

ASSIGNED = KnowledgeSource(
    "acme",
    NS,
    "helper",
    "mcp",
    SID,
    access=NAMESPACE_ACCESS,
    credential_mode="worker",
    worker_subject="sa:rows",
)
# A source worker's own registration.
REGISTERED = KnowledgeSource(
    "acme",
    NS,
    "helper",
    "mcp",
    SID,
    worker_history=WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}"),
)


def test_a_profile_change_of_an_assigned_source_is_applied_and_of_a_registration_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source assigned to a worker subject takes a profile, with no backfill: its
    copies take it at their next upload. A source worker's own registration does not."""
    applied: list[str] = []

    async def apply(src: KnowledgeSource, sent: SourceProfile) -> ProfileAnswer:
        applied.append(src.name)
        return ProfileAnswer(profile_version=1, digest="d", changed=True)

    async def registration(src: KnowledgeSource) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(source_profile, "apply", apply)
    monkeypatch.setattr(source_ops, "card_update_registration", registration)
    sent = _profile(facets=[PRIORITY])
    body = KnowledgeSourceUpdateInput(org="acme", namespace=NS, name="helper", profile=sent)
    out = asyncio.run(source_ops._set_profile(ASSIGNED, body, sent))
    assert (applied, out.profile is not None, out.derivation) == (["helper"], True, None)
    with pytest.raises(ValidationError) as refused:
        asyncio.run(source_ops._set_profile(REGISTERED, body, sent))
    assert refused.value.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    assert applied == ["helper"]


KEYED = {
    "id": "error_codes",
    "pattern": r"\berror (?P<code>[0-9]{1,4})\b",
    "address": {"template": "https://errors.example.com/{code}", "context": "none"},
    "output": [{"type": "key", "kind": "error_code", "capture": "code"}],
}


@pytest.mark.parametrize(
    ("keys", "field"),
    [
        ({"boilerplate": [{"id": "footer", "pattern": r"\n-- footer"}]}, "profile.boilerplate"),
        ({"extractors": [KEYED]}, "profile.extractors[0]"),
    ],
    ids=["strip rule", "key output"],
)
async def test_a_profile_of_a_worker_source_refuses_the_rules_its_put_never_runs(
    keys: dict[str, Any], field: str
) -> None:
    """Fails when a source whose copies a worker uploads, which its apply and its dry
    run both check, takes a strip rule or a key output that no put of its copies runs,
    or when a source the server syncs is refused them."""
    p = _profile(**keys)
    with pytest.raises(ValidationError) as refused:
        await source_profile.validate_all("acme", NS, p, kind=ASSIGNED.kind)
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "worker_source_rule",
        field,
    )
    await source_profile.validate_all("acme", NS, p, kind="web")


async def test_inspect_answers_an_assigned_sources_profile_with_no_re_derivation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An assigned source shows the profile its copies take, and no re-derivation, which
    runs for none of its copies; a source worker's own registration shows none."""
    from server.knowledge.app import item_derive

    asked: list[str] = []

    async def read(src: KnowledgeSource) -> profiles.StoredProfile:
        return profiles.StoredProfile(_profile(facets=[PRIORITY]), 3)

    async def shown(src: KnowledgeSource, *_: Any, **__: Any) -> None:
        asked.append(src.name)

    monkeypatch.setattr(source_profile, "read", read)
    monkeypatch.setattr(item_derive, "shown_derivation", shown)
    out = KnowledgeSourceInspectOutput(name="helper", kind="mcp", namespace=NS)
    await source_ops._fill_profile(ASSIGNED, out, counts=True)
    assert out.profile is not None and [r.id for r in out.profile.facets] == ["priority"]
    assert (out.profile_version, out.derivation, asked) == (3, None, [])
    none = KnowledgeSourceInspectOutput(name="helper", kind="mcp", namespace=NS)
    await source_ops._fill_profile(REGISTERED, none)
    assert (none.profile, none.profile_version) == (None, None)
