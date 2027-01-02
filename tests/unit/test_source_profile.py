"""Source profiles: rule kinds that never keep an item out, the rows a profile is stored
as, its digests, the patch a change is, and the checks a merged profile passes. A defect
these fail on: a profile kind that is an exclusion kind, a decode that drops a later
build's keys, a digest that depends on key order, an audit summary that holds a rule's
text, a change that clears a key it did not send, and a refusal that is not one
`VALIDATION_FAILED` with its reason and field."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import fail_closed
from server.core import diagnostics, hashing, request_tail, request_work
from server.core.ch import current_query_tag, query_tag, sequential_reads_active, set_query_tag
from server.core.ch_errors import retry_may_pass
from server.core.errors import (
    AuthInsufficientError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import LabelScope
from server.identity.domain import relations
from server.knowledge.api.models_knowledge import KnowledgeListInput
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceAddOutput,
    KnowledgeSourceEntry,
    KnowledgeSourceInspectOutput,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
    ProfilePreview,
)
from server.knowledge.app import (
    item_derive,
    item_links_read,
    item_links_write,
    key_outputs,
    mirrors,
    source_access,
    source_corpus,
    source_listing,
    source_profile,
    source_publication,
    sources,
)
from server.knowledge.app.item_links_read import EVERY_EXTRACTOR, LinkScope
from server.knowledge.app.source_access import Admitted
from server.knowledge.domain import assigned_source
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.addresses import strip_mirror
from server.knowledge.domain.source_profile import (
    PROFILE_RULE_KINDS,
    ProfileUnreadable,
    SourceProfile,
    StoredProfile,
    is_profile_kind,
)
from server.knowledge.domain.source_rules import RULE_KINDS
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    OBSERVED_ACCESS,
    KnowledgeSource,
    mirror_uri,
)
from server.knowledge.store import source_rules as rules_store
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.sources import AssignedStamp
from server.observability import degradations
from server.observability.event_args import request_work_columns
from server.transport.http import server_timing_header
from tests.fixtures.links.relation_seed_world import world as relation_world
from tests.unit.source_profile_world import SOURCE, ProfileWorld
from tests.unit.source_profile_world import profile_world as profile_world  # the fixture
from tests.unit.test_item_links_write import Store, stored
from tests.unit.test_item_links_write import doc as links_doc
from tests.unit.test_item_links_write import links as links  # the fixture

# The store's statement, before the unit suite's stand-in replaces it.
REAL_PROFILE_ROWS = rules_store.profile_rows


def test_no_profile_kind_is_an_exclusion_kind() -> None:
    assert not set(PROFILE_RULE_KINDS) & set(RULE_KINDS)


def test_each_profile_kind_is_a_lower_case_word() -> None:
    assert all(re.fullmatch(r"[a-z_]+", kind) for kind in PROFILE_RULE_KINDS)
    assert len(set(PROFILE_RULE_KINDS)) == len(PROFILE_RULE_KINDS)


def test_a_profile_kind_is_told_from_an_exclusion_kind() -> None:
    assert is_profile_kind("reference") and is_profile_kind("profile")
    assert not is_profile_kind("document") and not is_profile_kind("future_kind")


# ---- the profile model, its rows and digests ----

FIXED_BY = {"id": "fixed_by", "field": "fixed_by", "relation": "fixed_by"}
PARENT = {
    "id": "parent",
    "field": "parent",
    "relation": "child_of",
    "template": "https://tracker.example.com/acme/{value}",
}
OWN = {"id": "own", "rule": "fixed_by"}


def _profile(**keys: Any) -> SourceProfile:
    return SourceProfile.model_validate(keys)


def _rows(
    p: SourceProfile, version: int = 1, extra: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    return [
        {"kind": kind, "rule_id": rule_id, "value": json.dumps(value), "version": version}
        for kind, rule_id, value in profiles.encode(p, version, extra=extra or {})
    ]


def test_encode_decode_round_trip() -> None:
    p = _profile(links=[FIXED_BY, PARENT], trust=[OWN, {"id": "ada", "author": "ada"}])
    stored = profiles.decode(_rows(p, 3)[::-1])  # the trust rows keep their order
    assert stored == StoredProfile(p, 3)
    # The profile row's version says when it was applied, and is no part of the profile.
    assert stored.row_version == 3 and stored == StoredProfile(p, 3, row_version=9)
    assert profiles.decode([]) == StoredProfile(SourceProfile())
    assert profiles.decode([]).row_version == 0


def test_the_digest_ignores_key_order() -> None:
    a = SourceProfile.model_validate({"links": [FIXED_BY], "person_edges": True})
    b = SourceProfile.model_validate(
        {"person_edges": True, "links": [dict(reversed(FIXED_BY.items()))]}
    )
    assert profiles.digest(a) == profiles.digest(b)


def test_class_digests_follow_their_fields_and_trust() -> None:
    base = _profile(links=[FIXED_BY])
    first = profiles.class_digests(base, ["links", "later"])
    assert len(first["links"]) == 16 and first["later"] == ""
    assert profiles.class_digests(_profile(links=[PARENT]), ["links"]) != {"links": first["links"]}
    with_trust = profiles.class_digests(_profile(links=[FIXED_BY], trust=[OWN]), ["links"])
    assert with_trust["links"] != first["links"]


def test_digest_text_parts_and_currency() -> None:
    assert profiles.digest_text({"links": "a", "x": ""}) == "links=a"
    assert profiles.digest_parts("links=a;x=b") == {"links": "a", "x": "b"}
    assert profiles.digest_parts("") == {}
    assert profiles.digest_current("links=a", {"links": "a", "x": ""})
    assert not profiles.digest_current("links=a;x=b", {"links": "a", "x": ""})
    assert profiles.digest_current("links=a;extractors=b", {"links": "a"})  # another build's
    assert not profiles.digest_current("", {"links": "a"})


def test_an_unknown_profile_key_survives_and_an_unknown_kind_is_skipped() -> None:
    rows = _rows(_profile(links=[FIXED_BY]), 2, extra={"later": [{"field": "x"}]})
    rows.append({"kind": "later", "rule_id": "p_later_a", "value": "{}", "version": 2})
    stored = profiles.decode(rows)
    assert stored.extra == {"later": [{"field": "x"}]}
    (kind, _, value), *_ = profiles.encode(stored.profile, 3, extra=stored.extra)
    assert kind == "profile" and value["later"] == [{"field": "x"}]


def test_a_row_that_does_not_decode_is_unreadable_and_named() -> None:
    with pytest.raises(ProfileUnreadable) as e:
        profiles.decode([{"kind": "profile", "rule_id": "p_profile", "value": "[1]"}])
    assert e.value.row == "p_profile"
    with pytest.raises(ProfileUnreadable) as e:
        profiles.decode([{"kind": "profile", "rule_id": "p_profile", "value": '{"links": 3}'}])
    assert e.value.row == "p_profile"
    rows = _rows(_profile(links=[FIXED_BY], trust=[OWN]))
    bad = {"kind": "trust", "rule_id": "p_trust_x", "value": '{"id": "x", "position": 1}'}
    with pytest.raises(ProfileUnreadable) as e:
        profiles.decode([*rows, bad])  # an entry that matches nothing
    assert e.value.row == "p_trust_x"
    # Each entry decodes, the policy does not: more entries than this build takes.
    many = [
        {
            "kind": "trust",
            "rule_id": f"p_trust_t{i}",
            "value": json.dumps({"id": f"t{i}", "rule": "r"}),
        }
        for i in range(profiles.TRUST_ENTRIES_MAX + 1)
    ]
    with pytest.raises(ProfileUnreadable) as e:
        profiles.decode(many)
    assert e.value.row == "trust"


def test_the_audit_summary_holds_no_rule_text() -> None:
    p = _profile(links=[PARENT], trust=[{"id": "ada", "author": "ada.lovelace"}])
    summary = profiles.audit_summary(p)
    assert [(s["kind"], s["id"]) for s in summary] == [
        ("links", "parent"),
        ("trust", "ada"),
        ("profile", "switches"),
    ]
    assert all(set(s) == {"kind", "id", "version", "sha256", "length"} for s in summary)
    text = json.dumps(summary)
    assert "tracker.example.com" not in text and "lovelace" not in text


def test_merge_keeps_keys_not_sent() -> None:
    stored = _profile(links=[FIXED_BY, PARENT], trust=[OWN])
    cleared = profiles.merge(stored, SourceProfile.model_validate({"trust": []}))
    assert cleared.links == stored.links and cleared.trust == []
    same = profiles.merge(stored, SourceProfile.model_validate({}))
    assert same == stored and profiles.digest(same) == profiles.digest(stored)


def test_null_list_key_is_refused() -> None:
    with pytest.raises(PydanticValidationError):
        SourceProfile.model_validate({"links": None})


def test_ids_are_unique_within_a_list() -> None:
    with pytest.raises(PydanticValidationError, match="each id once"):
        _profile(links=[FIXED_BY, FIXED_BY])


def test_rule_changes_names_ids() -> None:
    changed = {**PARENT, "template": "https://tracker.example.com/other/{value}"}
    after = _profile(links=[changed, {**FIXED_BY, "id": "c"}], person_edges=True)
    got = profiles.rule_changes(_profile(links=[FIXED_BY, PARENT]), after)
    assert {k: v.model_dump() for k, v in got.items()} == {
        "links": {"added": ["c"], "removed": ["fixed_by"], "changed": ["parent"]},
        "settings": {"added": [], "removed": [], "changed": ["person_edges"]},
    }
    assert "other" not in json.dumps({k: v.model_dump() for k, v in got.items()})


# ---- the checks of a merged profile ----


def _refusal(p: SourceProfile) -> ValidationError:
    with pytest.raises(ValidationError) as e:
        source_profile.validate(p, relation_world(retired=("blocks",)))
    return e.value


@pytest.mark.parametrize(
    ("keys", "reason", "field"),
    [
        (
            {"links": [{**FIXED_BY, "relation": "fixxes"}]},
            "relation_unknown",
            "profile.links[0].relation",
        ),
        (
            {"links": [{**FIXED_BY, "relation": "blocks"}]},
            "relation_retired",
            "profile.links[0].relation",
        ),
        (
            {"links": [FIXED_BY, {**FIXED_BY, "id": "two", "to": "entity", "entity_kind": "team"}]},
            "profile_endpoint_type",
            "profile.links[1].to",
        ),
        (
            {"links": [{**FIXED_BY, "entity_kind": "team"}]},
            "profile_endpoint_type",
            "profile.links[0].entity_kind",
        ),
        (
            {"links": [{**FIXED_BY, "attributes": {"weight": "1"}}]},
            "profile_attribute",
            "profile.links[0].attributes",
        ),
        (
            {
                "links": [
                    {
                        "id": "t",
                        "field": "x",
                        "relation": "tracks",
                        "attributes": {"weight": "many"},
                    }
                ]
            },
            "profile_attribute",
            "profile.links[0].attributes",
        ),
        (
            {"links": [{**FIXED_BY, "template": "{value}/{value}"}]},
            "profile_template",
            "profile.links[0].template",
        ),
        (
            {"links": [{**FIXED_BY, "template": "https://x.example.com/"}]},
            "profile_template",
            "profile.links[0].template",
        ),
        (
            {
                "links": [{**FIXED_BY, "to": "person", "template": "{value}@x"}],
                "person_edges": True,
            },
            "profile_template",
            "profile.links[0].template",
        ),
        ({"links": [{**FIXED_BY, "to": "person"}]}, "person_edges_off", "profile.links[0].to"),
        (
            {
                "links": [{**FIXED_BY, "to": "entity", "entity_kind": "person"}],
                "person_edges": True,
            },
            "profile_endpoint_type",
            "profile.links[0].entity_kind",
        ),
        (
            {"links": [{**FIXED_BY, "template": "Entity:Person/{value}"}]},
            "profile_endpoint_type",
            "profile.links[0].template",
        ),
        ({"links": [{**FIXED_BY, "id": "text"}]}, "rule_id_reserved", "profile.links[0].id"),
        (
            {"links": [{**FIXED_BY, "relation": "supersedes"}]},
            "relation_reserved",
            "profile.links[0].relation",
        ),
    ],
)
def test_each_validate_reason(keys: dict[str, Any], reason: str, field: str) -> None:
    e = _refusal(_profile(**keys))
    assert (e.code, e.extra["reason"], e.extra["field"]) == ("VALIDATION_FAILED", reason, field)
    assert e.message.startswith(field + ": ")


def test_a_rule_naming_a_decision_relation_says_who_writes_it() -> None:
    e = _refusal(_profile(links=[{**FIXED_BY, "relation": "Restated by"}]))
    assert (e.extra["reason"], e.extra["field"]) == (
        "relation_reserved",
        "profile.links[0].relation",
    )
    assert e.message == (
        "profile.links[0].relation: relation restates is written only by Loom, from decision "
        "lineage; use another relation, registered under a name of your own"
    )


def test_a_rule_under_a_spelling_of_a_relation_named_as_a_decision_inverse_is_refused() -> None:
    """Fails when a namespace relation an earlier build stored under a decision relation's
    inverse still resolves its inverse or aliases: a rule would store links under the
    decision relation's spelling."""
    ix = relations.index(
        [relations.RelationDef("revised_by", inverse="amended_by", aliases=("amends",))]
    )
    for spelling in ("amends", "amended_by"):
        with pytest.raises(ValidationError) as e:
            source_profile.validate(_profile(links=[{**FIXED_BY, "relation": spelling}]), ix)
        assert (e.value.extra["reason"], e.value.extra["field"]) == (
            "relation_unknown",
            "profile.links[0].relation",
        )


def test_a_valid_profile_passes() -> None:
    p = _profile(
        links=[
            FIXED_BY,
            PARENT,
            {
                "id": "team",
                "field": "team",
                "relation": "member_of",
                "to": "entity",
                "entity_kind": "team",
            },
            {"id": "owner", "field": "assignee", "relation": "mentions", "to": "person"},
            {
                "id": "cause",
                "field": "reporter",
                "relation": "caused_by",
                "to": "person",
                "reverse": True,
            },
        ],
        person_edges=True,
    )
    source_profile.validate(p, relation_world())


def test_unknown_relation_text_is_the_helpers() -> None:
    index = relation_world(retired=("blocks",))
    e = _refusal(_profile(links=[{**FIXED_BY, "relation": "fixxes"}]))
    assert e.message == "profile.links[0].relation: " + relations.unknown_text(
        "fixxes", index, writable=True
    )


def _update(**fields: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput.model_validate(
        {"org": "acme", "namespace": "eng", "name": "tickets", **fields}
    )


async def _handled(
    monkeypatch: pytest.MonkeyPatch, src: KnowledgeSource, **fields: Any
) -> KnowledgeSourceUpdateOutput:
    """`knowledge.source.update` of `src` with `fields`, routed as the handler routes it."""
    monkeypatch.setattr(sources, "_source_to_update", AsyncMock(return_value=src))
    return await sources.handle_knowledge_source_update(_update(**fields))


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"profile": {"links": []}, "paused": True}, "profile_alone"),
        ({"profile": {"links": []}, "add_items": [{"id": "x"}]}, "profile_alone"),
        ({"profile": {"links": []}, "preview_sha256": "0" * 64}, "profile_alone"),
        ({"derivation": "cancel", "paused": True}, "derivation_alone"),
        ({"derivation": "resume", "profile": {"links": []}}, "derivation_alone"),
    ],
)
def test_profile_refusals_share_one_code(fields: dict[str, Any], reason: str) -> None:
    with pytest.raises(ValidationError) as e:
        sources._require_derivation_alone(_update(**fields))
        sources._require_profile_alone(_update(**fields))
    field = "derivation" if reason == "derivation_alone" else "profile"
    assert (e.value.code, e.value.extra["reason"], e.value.extra["field"]) == (
        "VALIDATION_FAILED",
        reason,
        field,
    )


def test_a_dry_run_without_profile_is_left_to_the_reads_as_check() -> None:
    # `_update` refuses one that sends no `reads_as` either (`nothing_to_preview`)
    sources._require_profile_alone(_update(dry_run=True))
    sources._require_profile_alone(_update(reads_as={"desk": ["group:support"]}, dry_run=True))


def test_derivation_with_the_defaults_of_other_fields_is_not_refused() -> None:
    sources._require_derivation_alone(
        _update(derivation="cancel", add_items=[], remove_links=[], confirm="", audience="team")
    )


def test_profile_with_the_defaults_of_other_fields_is_not_refused() -> None:
    sources._require_profile_alone(
        _update(
            profile={}, add_items=[], remove_links=[], confirm="", dry_run=True, audience="team"
        )
    )


@pytest.mark.parametrize(("sources", "statements"), [(40, 1), (200, 4)])
def test_read_profile_rows_bounds_the_sources_a_statement_takes(
    monkeypatch: pytest.MonkeyPatch, sources: int, statements: int
) -> None:
    """A statement takes as many sources as can hold no more rows than it reads, so no
    profile is cut short."""
    sent: list[tuple[str, dict[str, Any]]] = []

    class Client:
        async def query_all(
            self, sql: str, params: dict[str, Any], **_: Any
        ) -> list[dict[str, Any]]:
            sent.append((sql, params))
            return [
                {
                    "namespace": ns,
                    "source_name": n,
                    "kind": "profile",
                    "rule_id": "p_profile",
                    "value": "{}",
                }
                for ns, n in params["pairs"]
            ]

    monkeypatch.setattr(rules_store, "profile_rows", REAL_PROFILE_ROWS)
    monkeypatch.setattr(rules_store, "_default_client", Client)
    names = [f"source-{i:03d}" for i in range(sources)]
    got = asyncio.run(source_profile.read_profile_rows("acme", "eng", names))
    assert len(sent) == statements and sorted(got) == names
    limit = int(sent[0][0].rsplit("LIMIT ", 1)[1])
    assert all(len(p["pairs"]) * profiles.PROFILE_ROWS_MAX <= limit for _, p in sent)
    sql, params = sent[0]
    assert "(namespace, source_name) IN {pairs:Array(Tuple(String, String))}" in sql
    assert {ns for _sql, p in sent for ns, _name in p["pairs"]} == {"eng"}
    assert params["kinds"] == [
        "profile",
        "trust",
        "reference",
        "facet",
        "machine_block",
        "boilerplate",
    ]


# ---- an admin's change and a writer's preview ----


async def test_profile_change_needs_namespace_admin_and_is_audited(
    profile_world: ProfileWorld,
) -> None:
    sent = SourceProfile.model_validate({"links": [PARENT], "trust": [OWN]})
    profile_world.admin = False
    with pytest.raises(AuthInsufficientError):
        await source_profile.apply(SOURCE, sent)
    assert profile_world.rows == [] and profile_world.audits == []
    profile_world.admin = True
    answer = await source_profile.apply(SOURCE, sent)
    assert (answer.profile_version, answer.changed) == (1, True)
    assert answer.digest == profiles.digest(profiles.merge(SourceProfile(), sent))
    assert profile_world.order == ["lease", "audit", "rows"]
    (audit,) = profile_world.audits
    assert audit["event_type"] == "knowledge.source.profile_changed"
    assert audit["actor"] == "ops@acme.com" and audit["subject"]["profile_version"] == 1
    assert [s["id"] for s in audit["subject"]["after"]] == ["parent", "own", "switches"]
    assert "tracker.example.com" not in json.dumps(audit)
    again = await source_profile.apply(SOURCE, sent)
    assert (again.profile_version, again.changed) == (1, False)
    assert len(profile_world.audits) == 1 and len(profile_world.inserts) == 1


async def test_an_apply_drops_this_replicas_declared_key_kinds_of_the_org(
    profile_world: ProfileWorld,
) -> None:
    """Fails when a search after an apply on this replica reads the key kinds the profile
    declared before it, until the cache's life ends, or another org's entry is dropped."""
    for org in (SOURCE.org, "globex"):
        key_outputs._DECLARED.put(org, {})
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"links": [PARENT]}))
    assert SOURCE.org not in key_outputs._DECLARED and "globex" in key_outputs._DECLARED


async def test_the_defaults_on_a_source_with_none_write_nothing(
    profile_world: ProfileWorld,
) -> None:
    answer = await source_profile.apply(SOURCE, SourceProfile.model_validate({"link_edges": True}))
    assert (answer.profile_version, answer.changed) == (0, False) and profile_world.rows == []


async def test_a_dropped_trust_entry_is_written_removed(profile_world: ProfileWorld) -> None:
    profile_world.store(
        SourceProfile.model_validate({"trust": [OWN, {"id": "ada", "author": "ada"}]}), 1
    )
    await source_profile.apply(SOURCE, SourceProfile.model_validate({"trust": [OWN]}))
    removed = [r for r in profile_world.inserts[0] if r["state"] == "removed"]
    assert [(r["rule_id"], r["value"], r["created_by"]) for r in removed] == [
        ("p_trust_ada", "{}", "ops@acme.com")
    ]
    assert sorted(profile_world.values()) == ["p_profile", "p_trust_own"]


async def test_profile_before_gate_refuses_with_retry(profile_world: ProfileWorld) -> None:
    profile_world.gate = False
    with pytest.raises(OverloadedError) as e:
        await source_profile.apply(SOURCE, SourceProfile.model_validate({"links": [FIXED_BY]}))
    assert e.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert profile_world.rows == []


async def test_an_invalid_change_writes_nothing(profile_world: ProfileWorld) -> None:
    with pytest.raises(ValidationError):
        await source_profile.apply(
            SOURCE, SourceProfile.model_validate({"links": [{**FIXED_BY, "to": "person"}]})
        )
    assert profile_world.rows == [] and profile_world.audits == []


async def test_an_apply_that_waited_on_a_removal_writes_nothing(
    profile_world: ProfileWorld,
) -> None:
    """A removal drops the source's profile rows under the lease: an apply that waited
    for it writes none back, so a later source of the name starts from the defaults."""
    profile_world.removed = True
    with pytest.raises(NotFoundError):
        await source_profile.apply(SOURCE, _profile(links=[FIXED_BY]))
    assert profile_world.order == ["lease"]
    assert profile_world.rows == [] and profile_world.audits == []


async def test_a_pass_memo_serves_a_profile_to_the_source_id_it_was_read_for(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a profile memoised in a pass for one source id serves another id of the
    same name, or when a second read for the same id reads the store again."""
    profile_world.store(_profile(links=[FIXED_BY]), 3)
    reads: list[Sequence[str]] = []
    real = profile_world.profile_rows

    async def counted(org: str, ns: str, names: Sequence[str], kinds: Any, **kw: Any) -> Any:
        reads.append(names)
        return await real(org, ns, names, kinds, **kw)

    monkeypatch.setattr(rules_store, "profile_rows", counted)
    key = (SOURCE.namespace, SOURCE.name)
    later = "11111111-2222-4333-8444-000000000002"
    with source_profile.pass_profiles({}):
        first = await source_profile.for_sources(SOURCE.org, [key], ids={key: SOURCE.source_id})
        again = await source_profile.for_sources(SOURCE.org, [key], ids={key: SOURCE.source_id})
        other = await source_profile.for_sources(SOURCE.org, [key], ids={key: later})
    assert (first[key].version, again[key].version) == (3, 3)
    assert other[key] == StoredProfile(SourceProfile())
    assert len(reads) == 2


async def test_a_later_source_of_the_name_starts_from_the_defaults(
    profile_world: ProfileWorld,
) -> None:
    """A source retired with its profile rows left active (an owner gone for good blanks
    none) leaves them under its name: the next source of the name reads and inspects the
    defaults at version 0, its first apply merges over the defaults, and the rows left
    are written removed."""
    profile_world.store(
        _profile(person_edges=True, links=[FIXED_BY], trust=[OWN, {"id": "ada", "author": "ada"}]),
        3,
    )
    for row in profile_world.rows:
        row["created_by"] = "bo@acme.com"
    later = replace(SOURCE, source_id="11111111-2222-4333-8444-000000000002")
    profile_world.source = later
    assert await source_profile.read(later) == StoredProfile(SourceProfile())
    out = KnowledgeSourceInspectOutput(name="tickets", kind="linear", namespace="eng")
    await sources._fill_inspected_profile(later, out, counts=False)
    assert (out.profile, out.profile_version) == (SourceProfile(), 0)

    answer = await source_profile.apply(later, _profile(trust=[OWN]))
    assert (answer.profile_version, answer.changed) == (1, True)
    live = profile_world.live()
    assert {(r["rule_id"], r["source_id"], r["created_by"]) for r in live} == {
        ("p_profile", later.source_id, "ops@acme.com"),
        ("p_trust_own", later.source_id, "ops@acme.com"),
    }
    stored = profiles.decode(live)
    assert stored.profile == _profile(trust=[OWN]) and stored.version == 1
    removed = [r for r in profile_world.inserts[0] if r["state"] == "removed"]
    assert [(r["rule_id"], r["value"]) for r in removed] == [("p_trust_ada", "{}")]


@pytest.mark.parametrize("call", [source_profile.apply, source_profile.preview])
async def test_a_change_over_an_unreadable_row_is_refused_and_names_it(
    profile_world: ProfileWorld, call: Any
) -> None:
    """A later release's row this build cannot decode: a change merged over the defaults
    would drop it, so the change is refused before anything is read or written."""
    profile_world.store(_profile(links=[FIXED_BY]), 1)
    profile_world.rows[0]["value"] = json.dumps({"links": [{"id": "x", "to": "group"}]})
    with pytest.raises(PreconditionFailedError) as e:
        await call(SOURCE, _profile(trust=[OWN]))
    assert e.value.extra["reason"] == "profile_unreadable"
    assert e.value.extra["row"] == "p_profile" and "p_profile" in e.value.message
    assert len(profile_world.inserts) == 0 and profile_world.audits == []


async def test_a_failed_profile_read_raises_as_the_store_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A store that cannot answer now is no unreadable profile: a retry may pass."""

    async def down(*_: Any, **__: Any) -> list[dict[str, Any]]:
        raise ConnectionError("store unavailable")

    monkeypatch.setattr(rules_store, "profile_rows", down)
    with pytest.raises(ConnectionError) as e:
        await source_profile.read(SOURCE)
    assert retry_may_pass(e.value)


async def test_inspect_answers_the_profile_and_notes_one_that_does_not_decode(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        sources.degradations, "partial", lambda op, effect, e: noted.append((op, effect))
    )
    profile_world.store(_profile(links=[FIXED_BY], trust=[OWN]), 2)
    out = KnowledgeSourceInspectOutput(name="tickets", kind="linear", namespace="eng")
    await sources._fill_inspected_profile(SOURCE, out, counts=False)
    assert out.profile_version == 2 and out.profile is not None
    assert [r.id for r in out.profile.links] == ["fixed_by"] and noted == []
    profile_world.rows[0]["value"] = "[]"
    unread = KnowledgeSourceInspectOutput(name="tickets", kind="linear", namespace="eng")
    await sources._fill_inspected_profile(SOURCE, unread, counts=False)
    assert unread.profile is None and unread.profile_version is None
    assert noted == [("knowledge.source.inspect", "profile_unread")]

    async def down(*_: Any, **__: Any) -> list[dict[str, Any]]:
        raise ConnectionError("store unavailable")

    # A read that fails is noted the same way: the rest of the answer stands.
    monkeypatch.setattr(rules_store, "profile_rows", down)
    failed = KnowledgeSourceInspectOutput(name="tickets", kind="linear", namespace="eng")
    await sources._fill_inspected_profile(SOURCE, failed, counts=False)
    assert failed.profile is None and failed.profile_version is None
    assert noted[1:] == [("knowledge.source.inspect", "profile_unread")]


# A removal a head row carries that the preview caller's label scope leaves out.
_LAPSED = "finance#0:default_label"


def _ticket(uri: str, content: str, **metadata: Any) -> DocumentRow:
    """A stored item of the `tickets` source in `eng`."""
    row = links_doc(uri, tags=("source:tickets",), content=content)
    return row.model_copy(update={"metadata": json.dumps(metadata), "namespace": "eng"})


def _sampling(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[DocumentRow],
    hidden: frozenset[str] = frozenset(),
    unread: frozenset[str] = frozenset(),
    rewritten: frozenset[str] = frozenset(),
) -> None:
    """The preview's draw answers the first `n` of `rows`, in order, the hash order of the
    draw. `hidden` among them carry a removal the caller's label scope leaves out; a read
    of the text of a hidden row, or of one in `unread`, fails the test, and the text read
    of one in `rewritten` answers a newer version that carries that removal. The head
    read answers what `documents.head_columns` selects, the columns asked and no other,
    for the addresses that hold a row, and the visibility check of a links read runs over
    those rows; the caller's reach holds every address in these cases."""
    by_uri = {
        r.source_uri: r.model_copy(update={"reach_removed": [_LAPSED]})
        if r.source_uri in hidden
        else r
        for r in rows
    }
    order = [r.source_uri for r in rows]

    async def sample(org: str, namespace: str, tag: str, n: int, **_: Any) -> list[str]:
        assert (namespace, tag) == ("eng", "source:tickets")
        return order[:n]

    async def scope(org: str, namespace: str, **_: Any) -> LinkScope:
        labels = LabelScope(targets=("eng",), unheld={"eng": (_LAPSED,)})
        return LinkScope(org, ("eng",), 0, None, (), labels, EVERY_EXTRACTOR)  # type: ignore[arg-type]

    async def heads(
        org: str, ns: str, uris: list[str], columns: Any, *, deleted: bool, **_: Any
    ) -> dict[str, Any]:
        selected = ("source_uri", "version", "superseded_at", *columns)
        return {
            u: {c: getattr(by_uri[u], c) for c in selected}
            for u in uris
            if u in by_uri and (deleted or by_uri[u].superseded_at is None)
        }

    async def reach(org: str, targets: Any, **_: Any) -> set[tuple[str, str]]:
        return set(targets)

    async def got(org: str, ns: str, uris: list[str], **_: Any) -> list[DocumentRow]:
        assert not (hidden | unread) & set(uris)
        again = {"reach_removed": [_LAPSED], "title": "written again"}
        return [
            r.model_copy(update=again | {"version": r.version + 1})
            if r.source_uri in rewritten
            else r
            for r in rows
            if r.source_uri in uris
        ]

    monkeypatch.setattr(source_profile.sources_store, "sample_source_uris", sample)
    monkeypatch.setattr(item_links_read, "scope_for", scope)
    monkeypatch.setattr(item_links_read.documents, "head_columns", heads)
    monkeypatch.setattr(item_links_read.link_targets, "readable_rows", reach)
    monkeypatch.setattr(source_profile.documents_store, "get_many_by_uris", got)
    monkeypatch.setattr(item_links_write, "load_relations", source_profile.load_relations)


async def test_preview_writes_nothing_and_hides_unreadable_items(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    readable = [f"https://tracker.example.com/acme/{n}" for n in (1, 2, 3)]
    hidden = "https://tracker.example.com/acme/secret"
    rows = [_ticket(u, f"see {u}/fix", parent="40") for u in [readable[0], hidden, *readable[1:]]]
    _sampling(monkeypatch, rows, frozenset({hidden}))
    got = await source_profile.preview(SOURCE, SourceProfile.model_validate({"links": [PARENT]}))
    assert got.sampled == 3 and [i.source_uri for i in got.items] == readable
    first = got.items[0]
    # `child_of` is stored under its registered name, the ends swapped
    assert sorted((a.asserter, a.relation, a.from_, a.to) for a in first.added) == [
        ("field:parent", "parent_of", "https://tracker.example.com/acme/40", readable[0]),
        ("stated:text", "references", readable[0], f"{readable[0]}/fix"),
    ]
    assert got.totals["added"] == 6 and got.totals["items_changed"] == 3
    assert got.totals["changed"] == 0
    assert got.rules["links"].added == ["parent"]
    assert links.calls == [] and profile_world.rows == [] and profile_world.audits == []
    assert hidden not in got.model_dump_json()


async def test_a_previewed_item_names_the_class_its_stored_row_holds(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each item a preview lists names the class of its stored row, so the MCP fence wraps
    what the preview quotes of a copied item; a row of no copied class names its own."""
    copied, written = (f"https://tracker.example.com/acme/{n}" for n in (1, 2))
    rows = [
        _ticket(copied, "see fix", parent="40").model_copy(update={"source_class": "imported"}),
        _ticket(written, "see fix", parent="40").model_copy(update={"source_class": "asserted"}),
    ]
    _sampling(monkeypatch, rows)
    got = await source_profile.preview(SOURCE, _profile(links=[PARENT]))
    assert [(i.source_uri, i.source_class) for i in got.items] == [
        (copied, "imported"),
        (written, "asserted"),
    ]


@pytest.mark.parametrize("stored", ["", "mirrored"])
async def test_a_previewed_item_whose_row_names_no_class_is_read_as_copied(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """Fails when an item whose stored row holds no class, or one Loom does not know, names
    the stored value, so the MCP fence does not wrap what the preview quotes of it."""
    uri = "https://tracker.example.com/acme/1"
    row = _ticket(uri, "see fix", parent="40").model_copy(update={"source_class": stored})
    _sampling(monkeypatch, [row])
    got = await source_profile.preview(SOURCE, _profile(links=[PARENT]))
    assert [(i.source_uri, i.source_class) for i in got.items] == [(uri, "imported")]


async def test_preview_leaves_out_an_item_deleted_since_the_sample(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sampled item whose head is deleted by the time the heads are read is not listed,
    and its text is not read."""
    kept, gone = (f"https://tracker.example.com/acme/{n}" for n in (1, 2))
    live = _ticket(kept, "no URL", parent="40")
    deleted = _ticket(gone, "no URL", parent="40")
    deleted = deleted.model_copy(update={"superseded_at": deleted.ingested_at})
    _sampling(monkeypatch, [live, deleted], unread=frozenset({gone}))
    got = await source_profile.preview(SOURCE, _profile(links=[PARENT]))
    assert got.sampled == 1 and [i.source_uri for i in got.items] == [kept]


async def test_preview_leaves_out_an_item_written_again_since_its_head_was_read(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sampled item written again after its head was read, with a removal the caller's
    label scope leaves out, is neither listed nor counted: the text read keeps to the
    version the visibility check read."""
    kept, moved = (f"https://tracker.example.com/acme/{n}" for n in (1, 2))
    rows = [_ticket(u, "no URL", parent="40") for u in (kept, moved)]
    _sampling(monkeypatch, rows, rewritten=frozenset({moved}))
    got = await source_profile.preview(SOURCE, _profile(links=[PARENT]))
    assert got.sampled == 1 and [i.source_uri for i in got.items] == [kept]
    assert moved not in got.model_dump_json() and "written again" not in got.model_dump_json()


async def test_a_preview_reads_the_text_of_the_items_it_samples_and_of_no_item_past_them(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run of a source that is not mirrored reads the text of the items it samples,
    in the sample's order, and of no item past the 200 it counts. Of 221 stored items the
    second was written again since its head was read, so it is not counted and the reads
    go one address further: eleven reads ask for the first 201 addresses, the last of
    them for the 201st alone, and the first 50 items kept are listed. Fails when it reads
    a text past the 200 it samples, asks for a text with no address, or counts another
    number as sampled."""
    # The sample answers these items in another order than that of their addresses.
    uris = [f"https://tracker.example.com/acme/{n}" for n in range(320, 99, -1)]
    rows = [_ticket(u, "no URL", parent="40") for u in uris]
    moved = uris[1]
    # a read of the text of an item past the 201st fails in the stand-in
    _sampling(monkeypatch, rows, unread=frozenset(uris[201:]), rewritten=frozenset({moved}))
    inner = source_profile.documents_store.get_many_by_uris
    asked: list[list[str]] = []  # the addresses of each text read, in the order made

    async def texts(org: str, ns: str, wanted: list[str], **kwargs: Any) -> list[DocumentRow]:
        asked.append(list(wanted))
        return await inner(org, ns, wanted, **kwargs)

    monkeypatch.setattr(source_profile.documents_store, "get_many_by_uris", texts)
    got = await source_profile.preview(SOURCE, _profile(links=[PARENT]))
    assert got.sampled == source_profile.PREVIEW_ITEMS == 200
    kept = [u for u in uris if u != moved]
    assert [i.source_uri for i in got.items] == kept[: source_profile.PREVIEW_LISTED]
    assert len(asked) == 11 and all(asked)
    assert asked[-1] == [uris[200]]
    assert [u for wanted in asked for u in wanted] == uris[:201]


async def test_preview_leaves_out_an_item_the_visibility_check_admits_as_a_mirrored_copy(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run of a source that is not mirrored samples the items the visibility check
    of a links read admits as ordinary rows, and retains no proof: an item the check
    answers an admission for, as it does for a mirrored copy, is neither listed nor
    counted and its text is not read. Fails when the draw keeps every address the check
    answers, whatever the answer."""
    kept, copy = (f"https://tracker.example.com/acme/{n}" for n in (1, 2))
    rows = [_ticket(u, "no URL", parent="40") for u in (kept, copy)]
    _sampling(monkeypatch, rows, unread=frozenset({copy}))
    inner = item_links_read.visible

    async def visible(org: str, scope: LinkScope, heads: Any) -> dict[Any, Admitted | None]:
        admission = Admitted("eng", {"namespace": "eng", "source_uri": copy}, {})
        return await inner(org, scope, heads) | {("eng", copy): admission}

    retained: list[Any] = []
    monkeypatch.setattr(item_links_read, "visible", visible)
    monkeypatch.setattr(source_publication, "retain", retained.append)
    got = await source_profile.preview(SOURCE, _profile(links=[PARENT]))
    assert got.sampled == 1 and [i.source_uri for i in got.items] == [kept]
    assert copy not in got.model_dump_json()
    assert retained == []


# ---- what an item the caller may not read leaves on a preview's request ----


def _statement(rows: int) -> None:
    """One statement of the request that read `rows` rows (`request_work.note_ch_summary`)."""
    request_work.note_ch_summary({"read_rows": rows, "read_bytes": 64 * rows, "elapsed_ns": 10**6})


def _counted(
    monkeypatch: pytest.MonkeyPatch,
    stored: int,
    withheld: frozenset[str] = frozenset(),
    unreached: frozenset[str] = frozenset(),
    *,
    mirrored: bool = False,
) -> list[tuple[Any, dict[str, Any]]]:
    """Over `_sampling`'s stand-ins, each read a preview sends notes one statement of the
    request, of as many rows as the store's summary would: the sample the `stored` rows of
    the source it reads past, the link scope a fixed number, each other read the addresses
    it is asked about. The namespace's withhold state notes none: its reads run in a
    context of their own (`NamespaceReads`), which binds no request. With `mirrored`, the
    link scope marks the request as one that read a mirror, as a plan that binds one does.
    A read of the namespace leaves out the addresses in `withheld` (`copy_freshness.kept`,
    through `served` too), and the caller's reach those in `unreached`. The calls of the
    withhold state's read, its namespaces and its keywords, in the order made."""
    sample = source_profile.sources_store.sample_source_uris
    scope = item_links_read.scope_for
    heads = item_links_read.documents.head_columns
    reach = item_links_read.link_targets.readable_rows
    texts = source_profile.documents_store.get_many_by_uris
    state: Any = object()  # what a read of the namespace withholds
    calls: list[tuple[Any, dict[str, Any]]] = []

    async def counted_sample(*args: Any, **kw: Any) -> list[str]:
        _statement(stored)
        return await sample(*args, **kw)

    async def counted_scope(org: str, namespace: str, **kw: Any) -> LinkScope:
        _statement(3)  # the read plan's registrations and the label scope's sets
        if mirrored:  # the plan binds a mirror
            request_work.mark_mirrored()
        return await scope(org, namespace, **kw)

    async def held(org: str, namespaces: Any, **kw: Any) -> Any:
        calls.append((list(namespaces), kw))
        return state

    async def kept(read: Any, org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        assert read is state
        asked = list(uris)
        if asked:  # the tags read of a native withhold; no address reads nothing
            _statement(len(asked))
        return [u for u in asked if u not in withheld]

    async def served(org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        asked = list(uris)
        return await kept(await held(org, [namespace]), org, namespace, asked) if asked else []

    async def counted_heads(
        org: str, ns: str, uris: list[str], columns: Any, **kw: Any
    ) -> dict[str, Any]:
        _statement(len(uris))
        return await heads(org, ns, uris, columns, **kw)

    async def counted_reach(org: str, targets: Any, **kw: Any) -> set[tuple[str, str]]:
        wanted = set(targets)
        _statement(len(wanted))  # the gate's check and the withheld copies' read
        return {t for t in await reach(org, wanted, **kw) if t[1] not in unreached}

    async def counted_texts(org: str, ns: str, uris: list[str], **kw: Any) -> list[DocumentRow]:
        _statement(len(uris))
        return await texts(org, ns, uris, **kw)

    monkeypatch.setattr(source_profile.sources_store, "sample_source_uris", counted_sample)
    monkeypatch.setattr(item_links_read, "scope_for", counted_scope)
    monkeypatch.setattr(source_profile.copy_freshness, "withheld", held)
    monkeypatch.setattr(source_profile.copy_freshness, "kept", kept)
    monkeypatch.setattr(source_profile.copy_freshness, "served", served)
    monkeypatch.setattr(item_links_read.documents, "head_columns", counted_heads)
    monkeypatch.setattr(item_links_read.link_targets, "readable_rows", counted_reach)
    monkeypatch.setattr(source_profile.documents_store, "get_many_by_uris", counted_texts)
    return calls


@dataclass(frozen=True)
class _Previewed:
    """What one preview leaves: its answer, the request's `Server-Timing` and ledger row
    figures, whether the request is marked the server's and as one that read a mirror,
    and the `degraded` entries it noted."""

    answer: ProfilePreview
    timing: str
    ledger: dict[str, str]
    unverified: bool
    mirrored: bool
    degraded: list[str]


async def _previewed() -> _Previewed:
    """A preview of a `parent` rule as an HTTP request of its own."""
    with request_work.http_owner({}):
        bag = request_work.begin()
        degradations.begin()
        got = await source_profile.preview(SOURCE, _profile(links=[PARENT]))
        timing = server_timing_header(9, 8, narrowed=False)
        return _Previewed(
            got,
            timing,
            request_work_columns(bag),
            bag.answered_unverified,
            bag.mirror_marked,
            degradations.current(),
        )


@pytest.mark.parametrize("beside", [True, False], ids=["beside", "alone"])
@pytest.mark.parametrize("how", ["removal", "withheld", "unreached"])
async def test_an_item_the_caller_may_not_read_moves_no_figure_of_a_preview(
    profile_world: ProfileWorld,
    links: Store,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    beside: bool,
) -> None:
    """Fails when the reads that draw a preview's sample and check it
    (`source_profile._readable`) count in its request: an item of the source the caller
    may not read, whose head carries a removal its label scope leaves out (`removal`),
    which a read of the namespace withholds (`withheld`) or which the caller's reach leaves
    out (`unreached`), would add the rows the sample reads past it, and its address in the
    withheld-copies, head and reach reads, to the request's `Server-Timing` and ledger row,
    which a world without that item leaves alone. Where it is the only item sampled
    (`alone`), the link scope and every check would run beside it and not without it, and
    the namespace's withhold state would be read beside it alone. The answer is the same
    in both, the withhold state is read once in each, for the home and its copy stamps,
    and the link scope and the text and head reads of the items the preview plans still
    count."""
    readable = [f"https://tracker.example.com/acme/{n}" for n in (1, 2)] if beside else []
    hidden = "https://tracker.example.com/acme/secret"
    held: dict[bool, list[tuple[Any, dict[str, Any]]]] = {}

    async def previewed(present: bool) -> _Previewed:
        uris = [*readable[:1], *[hidden] * present, *readable[1:]]
        rows = [_ticket(u, f"see {u}/fix", parent="40") for u in uris]
        removed = frozenset({hidden}) if how == "removal" else frozenset()
        _sampling(monkeypatch, rows, removed, unread=frozenset({hidden}))
        held[present] = _counted(
            monkeypatch,
            len(rows),
            withheld=frozenset({hidden}) if how == "withheld" else frozenset(),
            unreached=frozenset({hidden}) if how == "unreached" else frozenset(),
        )
        return await _previewed()

    without = await previewed(False)
    got = await previewed(True)

    assert [i.source_uri for i in got.answer.items] == readable
    assert got.answer.sampled == len(readable)
    assert got.answer == without.answer
    assert (got.timing, got.ledger) == (without.timing, without.ledger)
    assert got.mirrored is without.mirrored is False
    assert got.unverified is without.unverified is False
    # One read of the home's withhold state, its stamps included (no `copy_namespaces`).
    assert held == {False: [(["eng"], {})], True: [(["eng"], {})]}
    # The link scope, and the text read and the head read of the items the preview plans.
    assert got.ledger["out_ch_statements"] == ("3" if beside else "1")


@pytest.mark.parametrize("how", ["removal", "withheld", "unreached"])
async def test_an_item_the_caller_may_not_read_leaves_the_mirror_mark_of_a_preview(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Fails when the caller's link scope is taken only for a sample a read of the
    namespace serves: its plan, which binds a mirror, marks the request as one that read a
    mirror, which sets the reply's `mirrored` flag and leaves out the `ch` and `pg` parts
    of `Server-Timing`, so a source whose only stored item the caller may not read would
    be marked where one with no item is not. The source here holds that item or none."""

    async def previewed(present: bool) -> _Previewed:
        hidden = "https://tracker.example.com/acme/secret"
        rows = [_ticket(hidden, f"see {hidden}/fix", parent="40")] if present else []
        removed = frozenset({hidden}) if how == "removal" else frozenset()
        _sampling(monkeypatch, rows, removed, unread=frozenset({hidden}))
        _counted(
            monkeypatch,
            len(rows),
            withheld=frozenset({hidden}) if how == "withheld" else frozenset(),
            unreached=frozenset({hidden}) if how == "unreached" else frozenset(),
            mirrored=True,
        )
        return await _previewed()

    without = await previewed(False)
    got = await previewed(True)

    assert got.answer == without.answer and got.answer.sampled == 0
    assert got.mirrored is without.mirrored is True
    assert (got.timing, got.ledger) == (without.timing, without.ledger)
    assert got.timing == "app;dur=9, handler;dur=8"


# An assigned source whose copies the preview's source holds in its home, unverified for
# longer than the copy bound.
_STALE = "33333333-3333-4333-8333-333333333333"
_STAMPED = datetime(2030, 5, 1, 12, 0, tzinfo=UTC)


@pytest.mark.copy_stamps
@pytest.mark.parametrize("stamps", ["past_bound", "unread"])
async def test_a_preview_reads_the_home_s_withhold_state_whatever_the_sample_holds(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch, stamps: str
) -> None:
    """Over the withhold state's own reads (`copy_freshness.withheld`), the stamps of the
    home's assigned sources stood in: a copy address of a source whose stamp is past the
    bound (`past_bound`), or of any source where the stamps cannot be read (`unread`), is
    neither listed nor counted and its text is not read, and the request's `degraded`
    entries are the same with that copy sampled and with no copy at all. Fails when the
    stamps are read only for a sample that holds a copy address, which notes
    `copy_stamps_unread` beside the copy alone, or are not read, which serves the copy."""
    readable = [f"https://tracker.example.com/acme/{n}" for n in (1, 2)]
    hidden = assigned_source.assigned_uri(_STALE, "page")
    reads: list[list[str]] = []

    async def assigned_in(org: str, namespaces: list[str], **_: Any) -> list[AssignedStamp]:
        reads.append(list(namespaces))
        if stamps == "unread":
            raise ConnectionError("store down")
        made = _STAMPED - timedelta(days=30)
        return [AssignedStamp(ns, "worker", _STALE, made) for ns in namespaces if ns == "eng"]

    async def no_states(*_: Any, **__: Any) -> dict[Any, Any]:
        return {}

    async def no_switch(*_: Any, **__: Any) -> set[tuple[str, str]]:
        return set()

    monkeypatch.setattr(source_profile.copy_freshness.store, "assigned_in", assigned_in)
    monkeypatch.setattr(source_profile.copy_freshness.store, "read_states_of", no_states)
    monkeypatch.setattr(source_profile.copy_freshness.retirements, "switched_in", no_switch)
    monkeypatch.setattr(source_profile.copy_freshness, "utc_now", lambda: _STAMPED)

    async def previewed(present: bool) -> _Previewed:
        source_profile.copy_freshness.reset()
        uris = [readable[0], *[hidden] * present, readable[1]]
        rows = [_ticket(u, f"see {u}/fix", parent="40") for u in uris]
        _sampling(monkeypatch, rows, unread=frozenset({hidden}))
        return await _previewed()

    without = await previewed(False)
    got = await previewed(True)

    assert [i.source_uri for i in got.answer.items] == readable
    assert got.answer == without.answer
    assert (got.timing, got.ledger) == (without.timing, without.ledger)
    unread = ["knowledge: copy_stamps_unread"] if stamps == "unread" else []
    assert got.degraded == without.degraded == unread
    assert reads == [["eng"], ["eng"]]


async def test_a_check_of_a_preview_s_sample_that_could_not_verify_marks_the_answer(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a check of the preview's sample that could not verify, run as private
    work, leaves the answer unmarked: the reach check fails closed, keeps no item, and the
    answer that lists none is the server's."""
    uri = "https://tracker.example.com/acme/1"
    _sampling(monkeypatch, [_ticket(uri, f"see {uri}/fix", parent="40")], unread=frozenset({uri}))

    async def unverified(org: str, targets: Any, **_: Any) -> set[tuple[str, str]]:
        fail_closed.note_answered_unverified()
        return set()

    monkeypatch.setattr(item_links_read.link_targets, "readable_rows", unverified)
    got = await _previewed()
    assert got.answer.sampled == 0 and got.answer.items == [] and got.unverified


@dataclass
class _Draw:
    """What a preview's draw read: the number of addresses each draw asked for, and the
    number of addresses each visibility check of a slice judged, in the order made; apart
    from what two draws compare by, the number of addresses each read of the withhold
    judged (`copy_freshness.kept`)."""

    asked: list[int]
    slices: list[int]
    held: list[int] = field(default_factory=list, compare=False)


def _hidden_world(
    monkeypatch: pytest.MonkeyPatch, how: str, hidden: list[str], readable: list[str]
) -> _Draw:
    """A source whose items in the draw's hash order are `hidden`, which the caller may not
    read as `how` says, then `readable`, over `_counted`'s stand-ins. `withheld` is the
    case a source can hold: a copy a read of its home withholds. Every address drawn is
    in the source's home and the statement already leaves out an item whose head carries
    a removal the caller does not hold, so `removal` and `unreached` (the reach check
    dropping an address alone) stand in for any item the checks drop after the draw."""
    rows = [_ticket(u, f"see {u}/fix", parent="40") for u in [*hidden, *readable]]
    gone = frozenset(hidden)
    _sampling(monkeypatch, rows, gone if how == "removal" else frozenset(), unread=gone)
    _counted(
        monkeypatch,
        len(rows),
        withheld=gone if how == "withheld" else frozenset(),
        unreached=gone if how == "unreached" else frozenset(),
    )
    sample = source_profile.sources_store.sample_source_uris
    visible = item_links_read.visible
    kept = source_profile.copy_freshness.kept
    draw = _Draw([], [])

    async def drawn(org: str, namespace: str, tag: str, n: int, **kw: Any) -> list[str]:
        draw.asked.append(n)
        return await sample(org, namespace, tag, n, **kw)

    async def checked(org: str, scope: LinkScope, heads: Any, *args: Any, **kw: Any) -> Any:
        heads = list(heads)
        draw.slices.append(len(heads))
        return await visible(org, scope, heads, *args, **kw)

    async def withheld(held: Any, org: str, namespace: str, uris: Any, **kw: Any) -> list[str]:
        uris = list(uris)
        draw.held.append(len(uris))
        return await kept(held, org, namespace, uris, **kw)

    monkeypatch.setattr(source_profile.sources_store, "sample_source_uris", drawn)
    monkeypatch.setattr(item_links_read, "visible", checked)
    monkeypatch.setattr(source_profile.copy_freshness, "kept", withheld)
    return draw


@pytest.mark.parametrize("how", ["removal", "withheld", "unreached"])
async def test_items_the_caller_may_not_read_that_hash_ahead_take_no_place_in_a_preview(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Two sources hold the same 300 items the caller reads; one also holds 300 the
    caller may not read, whose addresses hash ahead of them (`_hidden_world`: `withheld`
    is the state a source holds, `removal` and `unreached` stand in for any item the
    checks drop after the draw). Fails when those items take places in the sample: the
    first 400 addresses would hold 300 of them and 100 readable items, so the preview
    would sample and list fewer items, sum fewer links and read fewer texts beside them
    than beside none, which tells the caller how many hidden items hash ahead. The one
    draw holds 2,000 addresses and its checks read on past them, a slice of 400 at a
    time, so the listed items, the sums and every figure of the request are the same in
    both."""
    readable = [f"https://tracker.example.com/acme/{n}" for n in range(1000, 1300)]
    hidden = [f"https://tracker.example.com/acme/secret-{n}" for n in range(300)]

    draw = _hidden_world(monkeypatch, how, [], readable)
    without = await _previewed()
    alone = _Draw(list(draw.asked), list(draw.slices))
    beside = _hidden_world(monkeypatch, how, hidden, readable)
    got = await _previewed()

    assert got.answer.sampled == without.answer.sampled == source_profile.PREVIEW_ITEMS
    listed = readable[: source_profile.PREVIEW_LISTED]
    assert [i.source_uri for i in got.answer.items] == listed
    assert got.answer == without.answer
    assert (got.timing, got.ledger) == (without.timing, without.ledger)
    assert (got.mirrored, got.unverified, got.degraded) == (False, False, [])
    assert (without.mirrored, without.unverified, without.degraded) == (False, False, [])
    # One draw in each world. A withheld copy leaves the draw before any slice is
    # checked; an item dropped after it fills most of the first slice.
    assert alone == _Draw([2000], [300])
    assert beside == _Draw([2000], [300] if how == "withheld" else [400, 200])


async def test_a_preview_s_draw_checks_at_most_its_bound_of_addresses(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The draw holds at most PREVIEW_DRAW_SLICES slices of 400 addresses: of a source
    whose first 2,000 addresses in hash order are items the checks drop, it checks five
    slices, keeps none of them and reads no text, and the items past them are neither
    listed nor counted. The draw and its checks count in no figure of the request."""
    readable = [f"https://tracker.example.com/acme/{n}" for n in range(1000, 1010)]
    hidden = [f"https://tracker.example.com/acme/secret-{n}" for n in range(2000)]
    draw = _hidden_world(monkeypatch, "unreached", hidden, readable)
    got = await _previewed()
    assert source_profile.PREVIEW_DRAW_SLICES == 5
    assert draw == _Draw([2000], [400] * 5)
    assert got.answer.sampled == 0 and got.answer.items == []
    # The link scope alone counts: no item is kept, so no text or head is read.
    assert got.ledger["out_ch_statements"] == "1"


async def test_a_source_whose_every_item_is_withheld_costs_its_preview_one_draw(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source whose every item a read of its home withholds, as a native withhold of
    the source itself or a stamp past the bound does, costs its dry run one draw and one
    read of the withhold over the whole draw, and no head read or visibility check: the
    sample is empty, as for a source with no item. Fails when the draw is read again with
    another statement of the source's rows, when the withhold is read a slice at a time,
    which while a native withhold applies reads the tags once a slice, or when an empty
    slice is checked."""
    hidden = [f"https://tracker.example.com/acme/secret-{n}" for n in range(2500)]
    draw = _hidden_world(monkeypatch, "withheld", hidden, [])
    got = await _previewed()
    assert draw == _Draw([2000], [])
    assert draw.held == [2000]
    assert got.answer.sampled == 0 and got.answer.items == []
    assert got.ledger["out_ch_statements"] == "1"


@pytest.mark.parametrize(
    ("dropped", "readable", "slices"),
    [(0, 1000, 1), (800, 1200, 3), (1600, 500, 5)],
    ids=["none_dropped", "two_slices_dropped", "last_slice"],
)
async def test_a_preview_s_checks_end_at_the_slice_that_keeps_400_items(
    profile_world: ProfileWorld,
    links: Store,
    monkeypatch: pytest.MonkeyPatch,
    dropped: int,
    readable: int,
    slices: int,
) -> None:
    """Of a source whose first `dropped` addresses are items the checks drop and whose
    next `readable` ones the caller reads, the checks stop at the slice that keeps the
    400th item the caller reads: the first with none dropped, the third past 800. Fails
    in those two cases when the checks read on past that slice, which checks every slice
    of the draw and keeps more than 400 items, whose highest numbers a range check would
    then read. Past 1,600 dropped the fifth slice, the draw's last, keeps the 400, which
    holds with or without the stop. The preview samples 200 and lists the first 50 in
    each."""
    kept = [f"https://tracker.example.com/acme/{n}" for n in range(1000, 1000 + readable)]
    hidden = [f"https://tracker.example.com/acme/secret-{n}" for n in range(dropped)]
    draw = _hidden_world(monkeypatch, "unreached", hidden, kept)
    got = await _previewed()
    assert draw == _Draw([2000], [400] * slices)
    assert draw.held == [min(dropped + readable, 2000)]  # the whole draw at once
    assert got.answer.sampled == source_profile.PREVIEW_ITEMS
    assert [i.source_uri for i in got.answer.items] == kept[: source_profile.PREVIEW_LISTED]


# A mirrored source and the mirror its copies are stored in.
MIRROR = "acl-" + "1" * 24
DRIVE = replace(SOURCE, access=MIRRORED_ACCESS, mirror=MIRROR)


def _copy(uri: str, content: str, **metadata: Any) -> DocumentRow:
    """The copy `DRIVE` holds of the item at `uri`, stored in its mirror."""
    row = _ticket(mirror_uri(uri, DRIVE.source_id), content, **metadata)
    return row.model_copy(update={"namespace": MIRROR, "tags": ["source-id:" + DRIVE.source_id]})


def _mirror(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[DocumentRow],
    admitted: set[str],
    ahead: frozenset[str] = frozenset(),
    unlisted: frozenset[str] = frozenset(),
) -> SimpleNamespace:
    """`rows` are the copies of the mirrored source `DRIVE`, in the order its listing
    selects them: the plan `source_access.prepare` answers admits a copy for as long as
    its address is in `admitted`, so a proof checked again after an address leaves it
    fails. For a copy in `ahead` the plan checks the access list of a row one version past
    the stored one. A copy in `unlisted` is one search and listing do not show the caller,
    though its list admits them. The listing's selection answers the copies the plan
    admits and shows, each in the namespace its row names, the page asked and the copy
    past it, leaves its own query tag set as `_Selection.read` does, and notes each call
    in the plan's `selections` and, in its `scoped`, whether the call ran as private work
    and under sequential reads. A read of the hash sample fails the test."""
    by_uri = {r.source_uri: r for r in rows}

    def document(uri: str) -> dict[str, Any]:
        row = by_uri[uri]
        return row.model_dump() | {"version": row.version + (uri in ahead)}

    async def check(candidates: list[dict[str, str]], *, live: bool = True) -> list[Admitted]:
        return [
            Admitted(DRIVE.namespace, c, document(c["source_uri"]))
            for c in candidates
            if c["source_uri"] in admitted
        ]

    async def same(items: list[Admitted]) -> list[Admitted]:
        return items

    plan = SimpleNamespace(
        org=DRIVE.org,
        check=check,
        settle=same,
        confirm=same,
        failed=False,
        unread=False,
        current=lambda _item: True,
        current_evidence=lambda _evidence: True,
        discoverable=lambda item: item.candidate["source_uri"] not in unlisted,
        serves_unasked=lambda _item: True,
        discovery_sources={(MIRROR, DRIVE.source_id): DRIVE.namespace},
        discovery_keys=lambda: ["anyone"],
        discovery_tags=lambda: [],
        selections=[],
        scoped=[],
    )

    async def prepare(org: str, namespaces: list[str]) -> SimpleNamespace:
        assert (org, namespaces) == (DRIVE.org, [DRIVE.namespace])
        return plan

    async def select(
        held: Any, asked: KnowledgeListInput, cursor: Any, **scope: Any
    ) -> tuple[list[Admitted], None]:
        plan.selections.append((held, asked, cursor, scope))
        plan.scoped.append((diagnostics.codes_only(), sequential_reads_active()))
        set_query_tag("knowledge.mirror.select")
        stored = [{"namespace": r.namespace, "source_uri": r.source_uri} for r in rows]
        shown = [a for a in await check(stored) if plan.discoverable(a)]
        return shown[: asked.limit + 1], None

    async def sample(*_args: Any, **_kwargs: Any) -> list[str]:
        raise AssertionError("a mirrored source's dry run reads no hash sample")

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_listing, "select", select)
    monkeypatch.setattr(source_profile.sources_store, "sample_source_uris", sample)
    return plan


def _stream(monkeypatch: pytest.MonkeyPatch, rows: list[DocumentRow]) -> None:
    """The mirror's candidate stream answers the copies `rows`, by served address, as the
    listing's own selection reads it under the ClickHouse authority."""

    @asynccontextmanager
    async def candidates(
        org: str, sources: dict[tuple[str, str], str], coarse: Any, observed_tags: list[str]
    ) -> AsyncIterator[AsyncIterator[dict[str, str]]]:
        assert observed_tags == []  # the plan binds no observed source
        assert (org, sources) == (DRIVE.org, {(MIRROR, DRIVE.source_id): DRIVE.namespace})

        async def stream() -> AsyncIterator[dict[str, str]]:
            for r in sorted(rows, key=lambda r: r.source_uri):
                yield {
                    "namespace": MIRROR,
                    "source_uri": r.source_uri,
                    "public_namespace": DRIVE.namespace,
                    "public_uri": strip_mirror(r.source_uri, r.tags),
                }

        yield stream()

    monkeypatch.setattr(source_listing.pg, "enabled", lambda: False)
    monkeypatch.setattr(source_listing.store, "list_candidates", candidates)


async def test_a_mirrored_preview_samples_the_copies_its_callers_listing_selects(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run of a mirrored source samples the copies its caller's listing of that
    source selects first, in the listing's order: one call of the selection, for the
    source alone, in the default order from its start. The selection answers the copy
    past the 200 a dry run samples, whose text is not read; the first 50 are listed and
    the answer retains one proof over the 200. Fails when the dry run takes its sample
    from anything but that selection."""
    # The listing selects these copies in another order than that of their addresses.
    copies = [f"https://tracker.example.com/acme/{n}" for n in range(300, 99, -1)]
    rows = [_copy(u, "no URL", parent="40") for u in copies]
    stored_at = [r.source_uri for r in rows]
    _sampling(monkeypatch, rows, unread=frozenset({stored_at[-1]}))
    plan = _mirror(monkeypatch, rows, set(stored_at))
    retained: list[Any] = []
    monkeypatch.setattr(source_corpus, "Proofs", lambda plan, items: (plan, items))
    monkeypatch.setattr(source_publication, "retain", retained.append)
    got = await source_profile.preview(DRIVE, _profile(links=[PARENT]))
    assert got.sampled == source_profile.PREVIEW_ITEMS == 200
    assert [i.source_uri for i in got.items] == copies[: source_profile.PREVIEW_LISTED]
    assert plan.selections == [
        (
            plan,
            KnowledgeListInput(org=DRIVE.org, namespace=DRIVE.namespace, limit=200),
            None,
            {"namespaces": [DRIVE.namespace], "source_id": DRIVE.source_id},
        )
    ]
    # the selection ran as private work, under sequential reads
    assert plan.scoped == [(True, True)]
    ((held, items),) = retained
    assert held is plan and [a.candidate["source_uri"] for a in items] == stored_at[:200]


async def test_preview_leaves_out_a_copy_search_and_listing_do_not_show_its_caller(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing's own selection, over the mirror's candidates, decides the sample: a
    copy the plan admits that search and listing do not show the caller is neither listed
    nor counted, its text is not read and the retained proof does not hold it."""
    kept, unlisted = (f"https://tracker.example.com/acme/{n}" for n in (1, 2))
    rows = [_copy(u, "no URL", parent="40") for u in (kept, unlisted)]
    shown, hidden = (r.source_uri for r in rows)
    _sampling(monkeypatch, rows, unread=frozenset({hidden}))
    select = source_listing.select
    plan = _mirror(monkeypatch, rows, {shown, hidden}, unlisted=frozenset({hidden}))
    monkeypatch.setattr(source_listing, "select", select)
    _stream(monkeypatch, rows)
    retained: list[Any] = []
    monkeypatch.setattr(source_corpus, "Proofs", lambda plan, items: (plan, items))
    monkeypatch.setattr(source_publication, "retain", retained.append)
    got = await source_profile.preview(DRIVE, _profile(links=[PARENT]))
    assert got.sampled == 1 and [i.source_uri for i in got.items] == [kept]
    assert unlisted not in got.model_dump_json()
    ((held, items),) = retained
    assert held is plan and [a.candidate["source_uri"] for a in items] == [shown]


async def test_preview_leaves_out_a_copy_whose_checked_row_is_not_the_one_it_reads(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The selection admits a copy on the access list of a newer row than the text read
    answers: the copy is neither listed nor counted, since the list that admitted the
    caller is not the list of the text."""
    kept, moved = (f"https://tracker.example.com/acme/{n}" for n in (1, 2))
    rows = [_copy(u, "no URL", parent="40") for u in (kept, moved)]
    stored_at = {r.source_uri for r in rows}
    _sampling(monkeypatch, rows)
    _mirror(monkeypatch, rows, stored_at, ahead=frozenset({rows[1].source_uri}))
    got = await source_profile.preview(DRIVE, _profile(links=[PARENT]))
    assert got.sampled == 1 and [i.source_uri for i in got.items] == [kept]
    assert moved not in got.model_dump_json()


async def test_preview_leaves_out_a_selected_copy_whose_candidate_names_another_mirror(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run of a mirrored source samples, of the copies its listing selects, those
    stored in the source's home: a selected copy whose candidate names another mirror is
    neither listed nor counted, its text is not read and the retained proof does not hold
    it. Fails when the dry run reads, in the source's home, the address of a copy selected
    in another mirror."""
    kept, elsewhere = (f"https://tracker.example.com/acme/{n}" for n in (1, 2))
    home, other = (_copy(u, "no URL", parent="40") for u in (kept, elsewhere))
    other = other.model_copy(update={"namespace": "acl-" + "2" * 24})
    _sampling(monkeypatch, [home, other], unread=frozenset({other.source_uri}))
    plan = _mirror(monkeypatch, [home, other], {home.source_uri, other.source_uri})
    # the selection streams only the mirrors its plan binds to a source
    plan.discovery_sources[(other.namespace, DRIVE.source_id)] = DRIVE.namespace
    retained: list[Any] = []
    monkeypatch.setattr(source_corpus, "Proofs", lambda plan, items: (plan, items))
    monkeypatch.setattr(source_publication, "retain", retained.append)
    got = await source_profile.preview(DRIVE, _profile(links=[PARENT]))
    assert got.sampled == 1 and [i.source_uri for i in got.items] == [kept]
    assert elsewhere not in got.model_dump_json()
    ((held, items),) = retained
    assert held is plan and [a.candidate["source_uri"] for a in items] == [home.source_uri]


@pytest.mark.parametrize("ended", [False, True])
async def test_a_previewed_copy_is_proved_again_before_the_answer_is_sent(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch, ended: bool
) -> None:
    """Fails when the preview keeps no proof of a mirrored copy it read: access to the
    copy that ends between the preview's check and the answer would still send its
    address, title and links."""
    uri = "https://tracker.example.com/acme/1"
    rows = [_copy(uri, "no URL", parent="40")]
    _sampling(monkeypatch, rows)
    admitted = {rows[0].source_uri}
    _mirror(monkeypatch, rows, admitted)
    sent: list[dict[str, Any]] = []

    async def app(scope: Any, receive: Any, send: Any) -> None:
        got = await source_profile.preview(DRIVE, _profile(links=[PARENT]))
        assert [i.source_uri for i in got.items] == [uri]
        if ended:  # the copy's access list no longer admits the caller
            admitted.clear()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": got.model_dump_json().encode()})

    async def deliver(message: dict[str, Any]) -> None:
        sent.append(message)

    answer = request_tail.RequestTailMiddleware(app)({"type": "http"}, None, deliver)
    if not ended:
        await answer
        assert uri.encode() in sent[-1]["body"]
        return
    with pytest.raises(request_tail.RequiredTailError):
        await answer
    assert sent == []


async def test_preview_plans_each_chunk_before_reading_the_next(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The heads of this sample fit one read and its visibility takes one check, and each
    chunk of texts is planned before the next is read, so a preview holds one chunk's
    texts at a time."""
    rows = [
        _ticket(f"https://tracker.example.com/acme/{n}", "no URL", parent="40")
        for n in range(100, 145)
    ]
    _sampling(monkeypatch, rows)
    events: list[str] = []

    def spy(owner: Any, name: str) -> None:
        inner = getattr(owner, name)

        async def call(*args: Any, **kwargs: Any) -> Any:
            events.append(name)
            return await inner(*args, **kwargs)

        monkeypatch.setattr(owner, name, call)

    spy(item_links_read.documents, "head_columns")
    spy(item_links_read, "visible")
    spy(source_profile.documents_store, "get_many_by_uris")
    spy(item_links_write, "preview_plan")
    got = await source_profile.preview(SOURCE, _profile(links=[PARENT]))
    assert got.sampled == 45 and got.totals["added"] == 45
    chunk = ["get_many_by_uris", "preview_plan", "head_columns"]
    assert events == ["head_columns", "visible", *chunk * 3]


async def test_a_mirrored_preview_keeps_the_request_tag_for_its_later_reads(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing's selection tags its own statements and leaves its tag set: the text
    reads a dry run makes after it run under the dry run's tag, the request's with the
    dry run's step after it. Fails when the selection's tag outlives the selection, which
    takes the request's tag off every later statement of the dry run."""
    rows = [_copy("https://tracker.example.com/acme/1", "no URL", parent="40")]
    _sampling(monkeypatch, rows)
    _mirror(monkeypatch, rows, {rows[0].source_uri})
    inner = source_profile.documents_store.get_many_by_uris
    tags: list[str] = []

    async def texts(*args: Any, **kwargs: Any) -> Any:
        tags.append(current_query_tag())
        return await inner(*args, **kwargs)

    monkeypatch.setattr(source_profile.documents_store, "get_many_by_uris", texts)
    with query_tag("knowledge.source.update req-1"):
        got = await source_profile.preview(DRIVE, _profile(links=[PARENT]))
    assert got.sampled == 1
    assert tags == ["knowledge.source.update req-1 knowledge.source.profile"]


@pytest.mark.parametrize(
    "after", [{"version": 2}, {"superseded_at": links_doc("-").ingested_at}, None]
)
async def test_preview_leaves_out_an_item_whose_head_moved_after_its_plan(
    profile_world: ProfileWorld,
    links: Store,
    monkeypatch: pytest.MonkeyPatch,
    after: dict[str, Any] | None,
) -> None:
    """An item is written again, and its newer row derived, between the read of its text
    and its chunk's plan, or deleted there, or its address holds no row by then: the
    heads read once the chunk is planned, a sequential read, answer `after` for it, and
    no head where `after` is None. The plan compared the text of the row the visibility
    check read with link rows a derive of the newer row stored, so the item is neither
    counted, listed nor receipted, and the end only its newer row states is nowhere in
    the answer. The other item of the chunk is listed and receipted."""
    kept, moved = (f"https://tracker.example.com/acme/{n}" for n in (1, 2))
    change, newer_change = (f"https://code.example.com/acme/app/changes/{n}" for n in (8, 9))
    rows = [_ticket(kept, "no address", fixed_by=change), _ticket(moved, "no address")]
    newer = _ticket(moved, "no address", fixed_by=newer_change)
    links.registered[("eng", "tickets")] = SOURCE.source_id
    links.profiles = [
        {"namespace": "eng", "source_name": "tickets", "source_id": SOURCE.source_id, **r}
        for r in _rows(_profile(links=[FIXED_BY]))
    ]
    await item_links_write.on_wave([stored(newer.model_copy(update={"version": 2}))])
    mark = links.mark()
    _sampling(monkeypatch, rows)
    inner = item_links_read.documents.head_columns
    reads: list[bool] = []  # of each head read, whether it ran under sequential reads

    async def heads(org: str, ns: str, uris: list[str], *args: Any, **kwargs: Any) -> Any:
        got = await inner(org, ns, uris, *args, **kwargs)
        reads.append(sequential_reads_active())
        if len(reads) > 1:  # the read after the chunk's plan
            head = got.pop(moved)
            if after is not None:
                got[moved] = head | after
        return got

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(item_links_read.documents, "head_columns", heads)
    monkeypatch.setattr(
        source_profile, "note_document", lambda ns, uri, **_: noted.append((ns, uri))
    )
    got = await source_profile.preview(SOURCE, _profile(trust=[OWN]))
    assert got.sampled == 1 and [i.source_uri for i in got.items] == [kept]
    assert got.totals["removed"] == 0 and got.totals["items_changed"] == 1
    assert moved not in got.model_dump_json() and newer_change not in got.model_dump_json()
    assert noted == [("eng", kept)]
    assert len(reads) == 2 and reads[1]  # the read after the plan is sequential
    assert links.since(mark) == []


async def test_a_trust_change_lists_the_links_it_rewrites_apart_from_new_ones(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A trust entry makes a link the item holds strong: the preview lists it under
    `changed` with its new authority, never as a link the item would gain."""
    uri = "https://tracker.example.com/acme/41"
    change = "https://code.example.com/acme/app/changes/9"
    row = _ticket(uri, "no address in the text", fixed_by=change)
    links.registered[("eng", "tickets")] = SOURCE.source_id
    links.profiles = [
        {"namespace": "eng", "source_name": "tickets", "source_id": SOURCE.source_id, **r}
        for r in _rows(_profile(links=[FIXED_BY]))
    ]
    await item_links_write.on_wave([stored(row)])
    mark = links.mark()
    _sampling(monkeypatch, [row])
    got = await source_profile.preview(SOURCE, _profile(trust=[OWN]))
    (item,) = got.items
    assert (item.added, item.removed, item.unchanged) == ([], [], 0)
    assert [(a.relation, a.from_, a.to, a.authority, a.authority_rule) for a in item.changed] == [
        ("fixes", change, uri, "strong", "own")
    ]
    assert {k: got.totals[k] for k in ("added", "changed", "unchanged", "items_changed")} == {
        "added": 0,
        "changed": 1,
        "unchanged": 0,
        "items_changed": 1,
    }
    assert links.since(mark) == []


async def test_refused_add_profile_stores_no_source(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused profile is refused before the source is stored, so the same add with a
    valid profile is no duplicate; an add without a profile asks for no admin."""
    added: list[str] = []

    async def add(input: KnowledgeSourceAddInput) -> KnowledgeSourceAddOutput:
        added.append(input.name)
        return KnowledgeSourceAddOutput(name=input.name, kind=input.kind, namespace=input.namespace)

    async def get_source(org: str, namespace: str, name: str, **_: Any) -> Any:
        return SOURCE if name in added else None

    monkeypatch.setattr(sources, "_add", add)
    monkeypatch.setattr(sources.store, "get_source", get_source)

    def adding(**fields: Any) -> KnowledgeSourceAddInput:
        base = {"org": "acme", "namespace": "eng", "name": "tickets", "kind": "linear"}
        return KnowledgeSourceAddInput.model_validate(base | fields)

    profile_world.admin = False
    with pytest.raises(AuthInsufficientError):
        await sources.handle_knowledge_source_add(adding(profile={"links": [FIXED_BY]}))
    profile_world.admin = True
    with pytest.raises(ValidationError) as e:
        await sources.handle_knowledge_source_add(
            adding(profile={"links": [{**FIXED_BY, "relation": "fixxes"}]})
        )
    assert e.value.extra["reason"] == "relation_unknown"
    profile_world.gate = False
    with pytest.raises(OverloadedError):
        await sources.handle_knowledge_source_add(adding(profile={"links": [FIXED_BY]}))
    assert added == [] and profile_world.rows == []
    # A dry run writes no profile row: it does not wait for the gate.
    dry = await sources.handle_knowledge_source_add(
        adding(profile={"links": [FIXED_BY]}, dry_run=True)
    )
    assert dry.profile is None and profile_world.rows == []
    profile_world.gate = True
    out = await sources.handle_knowledge_source_add(adding(profile={"links": [FIXED_BY]}))
    assert out.profile is not None and out.profile.profile_version == 1
    assert "profile" in out.model_dump() and "profile" not in dry.model_dump()
    profile_world.admin = False
    await sources.handle_knowledge_source_add(adding(name="notes"))
    assert added == ["tickets", "tickets", "notes"]


async def test_an_add_whose_profile_fails_after_the_store_answers_the_source(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The source is stored before its profile is applied: a failed apply answers the
    stored source without `profile` and names why in `degraded`, never an error whose
    retry reads as a duplicate name."""

    async def add(input: KnowledgeSourceAddInput) -> KnowledgeSourceAddOutput:
        return KnowledgeSourceAddOutput(name=input.name, kind=input.kind, namespace=input.namespace)

    async def get_source(org: str, namespace: str, name: str, **_: Any) -> Any:
        return SOURCE

    async def busy(src: Any, sent: SourceProfile) -> Any:
        raise OverloadedError("the sources lease is held", reason="lease_busy")

    monkeypatch.setattr(sources, "_add", add)
    monkeypatch.setattr(sources.store, "get_source", get_source)
    monkeypatch.setattr(source_profile, "apply", busy)
    sent = {"org": "acme", "namespace": "eng", "name": "tickets", "kind": "linear"}
    with degradations.scoped():
        out = await sources.handle_knowledge_source_add(
            KnowledgeSourceAddInput.model_validate(sent | {"profile": {"links": [FIXED_BY]}})
        )
        noted = degradations.current()
    assert (out.name, out.profile) == ("tickets", None) and "profile" not in out.model_dump()
    assert [n.split(" (")[0] for n in noted] == ["knowledge.source.add: profile_not_stored"]


async def test_an_update_previews_or_applies_the_profile_alone(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview answers the source's name and the preview, reads no registration and
    holds every other field at its default, of a source that holds an item and a
    repository; an apply reads the registration before it stores a row and answers it
    beside the profile."""
    read: list[Any] = []
    item = {"type": "project", "id": "p1"}
    held = replace(SOURCE, items=[{"type": "project", "id": "p0"}], repo="org-a/notes")

    async def preview(src: Any, sent: SourceProfile) -> ProfilePreview:
        return ProfilePreview(sampled=0, items=[], totals={})

    async def registration(src: Any) -> dict[str, Any]:
        read.append((src, len(profile_world.rows)))
        return {"items": [item], "repo": "org-a/plans"}

    async def source(input: Any) -> Any:
        return held

    monkeypatch.setattr(source_profile, "preview", preview)
    monkeypatch.setattr(sources, "card_update_registration", registration)
    monkeypatch.setattr(sources, "_source_to_update", source)
    update = sources.handle_knowledge_source_update
    dry = await update(_update(profile={"links": [FIXED_BY]}, dry_run=True))
    assert dry.preview is not None and dry.profile is None and profile_world.rows == []
    assert "profile" not in dry.model_dump() and dry.model_dump()["preview"]["sampled"] == 0
    assert read == []
    alone = KnowledgeSourceUpdateOutput(name=SOURCE.name, preview=dry.preview)
    assert dry.model_dump() == alone.model_dump()
    applied = await update(_update(profile={"links": [FIXED_BY]}))
    assert applied.profile is not None and applied.profile.changed and applied.preview is None
    assert "preview" not in applied.model_dump()
    assert read == [(held, 0)] and profile_world.rows  # read before the apply stored a row
    assert (applied.items, applied.repo) == ([item], "org-a/plans")


async def test_a_preview_counts_the_items_its_apply_would_re_derive(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [_ticket("https://tracker.example.com/acme/1", "no URL", parent="40")]
    _sampling(monkeypatch, rows)
    profile_world.copies = 30
    got = await source_profile.preview(SOURCE, SourceProfile.model_validate({"links": [PARENT]}))
    assert got.backfill is not None and (got.backfill.items, got.backfill.classes) == (
        30,
        ["links"],
    )
    # A change no class this build applies reads differently re-derives nothing.
    same = await source_profile.preview(SOURCE, SourceProfile())
    assert same.backfill is not None and (same.backfill.items, same.backfill.classes) == (0, [])
    assert profile_world.derive_rows == {}


async def test_an_observed_sources_preview_samples_the_copies_its_callers_listing_selects(
    profile_world: ProfileWorld, links: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An observed source's copies live in its namespace's mirror, as a mirrored source's
    do, and the plan's check of each decides who reads it. A dry run of one samples the
    copies its caller's listing of that source selects first, as one of a mirrored source
    does, and draws nothing by hash. Fails when it draws the mirror's copies by hash as
    items of the namespace: the visibility check of a links read maps a copy of a mirror
    the plan binds to its admission, never to an ordinary item's None, so the draw keeps
    none of them and the preview samples nothing however many the caller reads."""
    observed = replace(DRIVE, access=OBSERVED_ACCESS)
    copies = [f"https://tracker.example.com/acme/{n}" for n in (1, 2, 3)]
    rows = [_copy(u, "no URL", parent="40") for u in copies]
    stored_at = [r.source_uri for r in rows]
    _sampling(monkeypatch, rows)
    plan = _mirror(monkeypatch, rows, set(stored_at))
    drawn: list[tuple[str, str]] = []

    async def sample(org: str, namespace: str, tag: str, n: int, **_: Any) -> list[str]:
        drawn.append((namespace, tag))
        return stored_at

    async def scope(org: str, namespace: str, **_: Any) -> LinkScope:
        # the caller's link scope binds the mirror for the observed source
        labels = LabelScope(targets=("eng",))
        return LinkScope(org, ("eng",), 0, plan, (MIRROR,), labels, EVERY_EXTRACTOR)  # type: ignore[arg-type]

    monkeypatch.setattr(source_profile.sources_store, "sample_source_uris", sample)
    monkeypatch.setattr(item_links_read, "scope_for", scope)
    monkeypatch.setattr(source_publication, "retain", lambda proofs: None)
    got = await source_profile.preview(observed, _profile(links=[PARENT]))
    assert got.sampled == 3 and [i.source_uri for i in got.items] == copies
    assert drawn == [] and len(plan.selections) == 1


async def test_a_mirrored_sources_preview_names_its_classes_and_counts_no_items(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mirrored source's copies are each shown only to the readers its access list
    admits, and its counts to no one: a writer's dry run names the classes its backfill
    re-derives and counts none of its copies."""
    drive = replace(DRIVE, kind="gdrive")
    plan = _mirror(monkeypatch, [], set())
    profile_world.copies = 30
    got = await source_profile.preview(drive, SourceProfile.model_validate({"links": [PARENT]}))
    assert got.backfill is not None and (got.backfill.items, got.backfill.classes) == (
        0,
        ["links"],
    )
    assert got.sampled == 0 and got.items == [] and len(plan.selections) == 1


async def test_an_apply_answers_the_backfill_and_an_admin_cancels_and_resumes_it(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def registration(src: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(sources, "card_update_registration", registration)
    monkeypatch.setattr(item_derive, "writer_actor", lambda: "user:ops")
    applied = await _handled(monkeypatch, SOURCE, profile={"links": [FIXED_BY]})
    assert applied.derivation is not None
    assert (applied.derivation.state, applied.derivation.profile_version) == ("backfill", 1)
    cancelled = await _handled(monkeypatch, SOURCE, derivation="cancel")
    assert cancelled.derivation is not None and cancelled.derivation.state == "cancelled"
    ((key, control),) = [k for k in profile_world.derive_rows]
    assert control == "item_derive_control:tickets" and key == "eng"
    assert profile_world.derive_rows[(key, control)]["action"] == "cancel"
    assert profile_world.derive_rows[(key, control)]["by"] == "user:ops"
    with pytest.raises(PreconditionFailedError) as again:
        await _handled(monkeypatch, SOURCE, derivation="cancel")
    assert again.value.extra["reason"] == "derivation_not_running"
    resumed = await _handled(monkeypatch, SOURCE, derivation="resume")
    assert resumed.derivation is not None and resumed.derivation.state == "backfill"
    with pytest.raises(PreconditionFailedError) as twice:
        await _handled(monkeypatch, SOURCE, derivation="resume")
    assert twice.value.extra["reason"] == "derivation_not_cancelled"


@pytest.mark.parametrize("action", ["cancel", "resume"])
def test_a_derivation_change_is_audited_with_its_action(action: str) -> None:
    row = sources.source_update_audit_subject(_update(derivation=action), {"name": "tickets"})
    assert row == {"org": "acme", "namespace": "eng", "name": "tickets", "derivation": action}


@pytest.mark.parametrize("access", [MIRRORED_ACCESS, OBSERVED_ACCESS])
async def test_an_apply_answers_no_backfill_for_a_mirrored_source_with_no_mirror(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch, access: str
) -> None:
    """A mirrored or observed source in a namespace with no live mirror holds no copy, so
    no lap runs for it: its apply answers no backfill. Fails when an observed source's
    registry row, which names no mirror, answers 500 after its profile is written."""
    drive = replace(SOURCE, kind="gdrive", access=access)
    profile_world.source = drive

    async def registration(src: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(sources, "card_update_registration", registration)
    monkeypatch.setattr(mirrors, "live_mirror", AsyncMock(return_value=""))
    applied = await _handled(monkeypatch, drive, profile={"links": [FIXED_BY]})
    assert applied.profile is not None and applied.profile.changed
    assert applied.derivation is None


async def test_an_observed_sources_backfill_runs_in_the_mirror_keyed_by_its_id(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An observed source's copies live in its namespace's live mirror, as a mirrored
    source's do, so its re-derivation rows sit there under its id, never its name, which
    a source added again would share. Fails when the apply or the cancel reads the
    registry row's missing mirror, or keys the rows by name."""
    observed = replace(SOURCE, kind="gdrive", access=OBSERVED_ACCESS)
    profile_world.source = observed
    mirror = "acl-" + "1" * 24

    async def registration(src: Any) -> dict[str, Any]:
        return {}

    async def live_mirrors(org: str, namespaces: Sequence[str], **_: Any) -> dict[str, str]:
        return dict.fromkeys(namespaces, mirror)

    monkeypatch.setattr(sources, "card_update_registration", registration)
    monkeypatch.setattr(mirrors, "live_mirror", AsyncMock(return_value=mirror))
    monkeypatch.setattr(mirrors, "live_mirrors", live_mirrors)
    monkeypatch.setattr(item_derive, "writer_actor", lambda: "user:ops")
    applied = await _handled(monkeypatch, observed, profile={"links": [FIXED_BY]})
    assert applied.derivation is not None and applied.derivation.state == "backfill"
    cancelled = await _handled(monkeypatch, observed, derivation="cancel")
    assert cancelled.derivation is not None and cancelled.derivation.state == "cancelled"
    assert list(profile_world.derive_rows) == [
        (mirror, f"item_derive_control:{observed.source_id}")
    ]


async def test_a_derivation_change_needs_a_namespace_admin_and_the_gate(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile_world.admin = False
    with pytest.raises(AuthInsufficientError):
        await _handled(monkeypatch, SOURCE, derivation="cancel")
    profile_world.admin, profile_world.gate = True, False
    with pytest.raises(OverloadedError) as e:
        await _handled(monkeypatch, SOURCE, derivation="cancel")
    assert e.value.extra["reason"] == "rollout_incomplete"
    assert profile_world.derive_rows == {}


@pytest.mark.parametrize("action", ["cancel", "resume"])
async def test_a_derivation_change_over_an_unreadable_row_is_refused_and_names_it(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """A later release's profile row this build cannot decode: this build's worker
    leaves the source out, so its laps are that release's, and a cancel or resume is
    refused as a profile change over the row is, with nothing written."""
    profile_world.store(_profile(links=[FIXED_BY]), 1)
    profile_world.rows[0]["value"] = json.dumps({"links": [{"id": "x", "to": "group"}]})
    with pytest.raises(PreconditionFailedError) as e:
        await _handled(monkeypatch, SOURCE, derivation=action)
    assert e.value.extra["reason"] == "profile_unreadable"
    assert e.value.extra["row"] == "p_profile" and "p_profile" in e.value.message
    assert profile_world.derive_rows == {}


async def test_the_listing_shows_a_lap_and_its_counts_only_where_counts_are_shown(
    profile_world: ProfileWorld,
) -> None:
    lap = {
        "source_id": SOURCE.source_id,
        "phase": "backfill",
        "profile_version": 2,
        "target_digest": profiles.digest_text(
            item_links_write.applied_digests(SourceProfile(), SourceProfile())
        ),
        "done": 1_200,
        "total": 5_000,
        "unprocessed": {"too_large": 2},
        "started_at": 1_800_000_000.0,
    }
    profile_world.derive_rows[("eng", "item_derive:tickets")] = lap
    stored = {"tickets": StoredProfile(SourceProfile(), 2)}
    shown = [KnowledgeSourceEntry(name="tickets", kind="linear")]
    await sources._fill_derivations("acme", [SOURCE], shown, stored, {"tickets"})
    d = shown[0].derivation
    assert d is not None and (d.state, d.profile_version, d.done, d.total) == (
        "backfill",
        2,
        1_200,
        5_000,
    )
    assert d.unprocessed == {"too_large": 2} and d.started_at.startswith("2027-01-15")
    hidden = [KnowledgeSourceEntry(name="tickets", kind="linear")]
    await sources._fill_derivations("acme", [SOURCE], hidden, stored, set())
    assert hidden[0].derivation is not None
    assert hidden[0].derivation.model_dump() == {
        "profile_version": 2,
        "state": "backfill",
        "done": 0,
        "total": 0,
        "unprocessed": {},
        "started_at": "",
        "finished_at": "",
    }
    profile_world.gate = False
    closed = [KnowledgeSourceEntry(name="tickets", kind="linear")]
    await sources._fill_derivations("acme", [SOURCE], closed, stored, {"tickets"})
    assert closed[0].derivation is None


# ---- unresolvable schemes ----


def _fleet(monkeypatch: pytest.MonkeyPatch, *, at: bool) -> list[int]:
    """The link target checks' fleet gate, open or shut; the migrations it was asked."""
    asked: list[int] = []

    async def fleet_at(_ch: Any, migration: int) -> bool:
        asked.append(migration)
        return at

    monkeypatch.setattr(source_profile.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(source_profile, "get_client", lambda: None)
    return asked


def test_a_profile_without_schemes_keeps_the_digest_and_row_it_had() -> None:
    """A build without the field digested and stored every profile without it: an empty
    list leaves both as they were, so no stored profile reads as changed."""
    p = _profile(links=[FIXED_BY])
    before = p.model_dump(mode="json")
    del before["unresolvable_schemes"], before["backports"]  # neither digested while empty
    assert profiles.digest(p) == hashing.sha256_value(before)
    [(_, _, row)] = [e for e in profiles.encode(p, 1, extra={}) if e[0] == "profile"]
    assert "unresolvable_schemes" not in row
    declared = _profile(links=[FIXED_BY], unresolvable_schemes=["legacy"])
    assert profiles.digest(declared) != profiles.digest(p)
    assert profiles.decode(_rows(declared, 2)) == StoredProfile(declared, 2)


def test_the_schemes_a_profile_takes_are_bounded() -> None:
    with pytest.raises(PydanticValidationError):
        _profile(unresolvable_schemes=[f"s{i}" for i in range(65)])
    with pytest.raises(PydanticValidationError):
        _profile(unresolvable_schemes=[""])


async def test_an_apply_stores_the_schemes_canonical_once_the_fleet_runs_the_checks(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _fleet(monkeypatch, at=False)
    sent = _profile(unresolvable_schemes=["Legacy:", "http://Docs.Example.com", "legacy"])
    with pytest.raises(OverloadedError) as e:
        await source_profile.apply(SOURCE, sent)
    assert e.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert asked == [381] and profile_world.rows == [] and profile_world.audits == []
    _fleet(monkeypatch, at=True)
    answer = await source_profile.apply(SOURCE, sent)
    assert answer.changed and len(profile_world.audits) == 1
    stored = profiles.decode(profile_world.live()).profile
    assert stored.unresolvable_schemes == ["https://docs.example.com", "legacy"]
    # sending them again in another spelling changes nothing
    again = await source_profile.apply(
        SOURCE, _profile(unresolvable_schemes=["LEGACY://", "https://docs.example.com"])
    )
    assert not again.changed


async def test_an_apply_waits_for_the_fleet_only_when_the_declared_schemes_change(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A declaration stored before a rollback stays on the source: its other edits, and
    the declaration's withdrawal, apply while a replica without the checks serves."""
    profile_world.store(_profile(unresolvable_schemes=["legacy"]), 1)
    asked = _fleet(monkeypatch, at=False)
    edit = await source_profile.apply(SOURCE, _profile(link_edges=False))
    assert edit.changed and asked == []
    stored = profiles.decode(profile_world.live()).profile
    assert (stored.link_edges, stored.unresolvable_schemes) == (False, ["legacy"])
    with pytest.raises(OverloadedError):
        await source_profile.apply(SOURCE, _profile(unresolvable_schemes=["issue", "legacy"]))
    assert asked == [381]
    withdrawn = await source_profile.apply(SOURCE, _profile(unresolvable_schemes=[]))
    assert withdrawn.changed and asked == [381]
    assert profiles.decode(profile_world.live()).profile.unresolvable_schemes == []


async def test_a_bad_scheme_is_refused_by_its_path(profile_world: ProfileWorld) -> None:
    with pytest.raises(ValidationError) as e:
        await source_profile.apply(SOURCE, _profile(unresolvable_schemes=["legacy", "https"]))
    assert e.value.extra["reason"] == "bad_scheme"
    assert e.value.extra["field"] == "profile.unresolvable_schemes[1]"
    assert profile_world.rows == []


async def test_an_add_declaring_schemes_waits_for_the_fleet_before_the_source_is_stored(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    added: list[str] = []

    async def add(input: KnowledgeSourceAddInput) -> KnowledgeSourceAddOutput:
        added.append(input.name)
        return KnowledgeSourceAddOutput(name=input.name, kind=input.kind, namespace=input.namespace)

    monkeypatch.setattr(sources, "_add", add)
    _fleet(monkeypatch, at=False)
    sent = KnowledgeSourceAddInput.model_validate(
        {
            "org": "acme",
            "namespace": "eng",
            "name": "tickets",
            "kind": "linear",
            "profile": {"unresolvable_schemes": ["legacy"]},
        }
    )
    with pytest.raises(OverloadedError):
        await sources.handle_knowledge_source_add(sent)
    assert added == []
    # a dry run stores nothing and does not wait
    await sources.handle_knowledge_source_add(sent.model_copy(update={"dry_run": True}))
    assert added == ["tickets"] and profile_world.rows == []
