"""A `github` source's backport rules (`SourceProfile.backports`,
server/knowledge/domain/kinds/github.py): the `backport_of` link a pull request's head
branch, title and labels give, the checks an apply runs on the rules, the source kinds
that may hold them and the fleet gate before one is stored. Defects these fail on: a
match that names the pull request itself or a later one, a rule that matches without its
labels, a rule this build cannot compile that retracts the stored link or lets a later
rule decide, a rule this build cannot compile compiled again at every wave, a check
that compiles on the event loop, a refusal that does not name the rule's part at fault,
backport rules stored on another kind, a profile with them stored, or a dry run of them
answered, while a replica would retract their links, and a profile without them
digesting otherwise than before. Every repository and pull request is made up here."""

from __future__ import annotations

import dataclasses
import json
import threading
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.auth import machines
from server.core.errors import OverloadedError, ValidationError
from server.knowledge.api.models_sources import KnowledgeSourceAddInput, KnowledgeSourceAddOutput
from server.knowledge.app import source_profile, sources
from server.knowledge.domain import reference_rules
from server.knowledge.domain import source_profile as profiles
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    Contribution,
    DeriveInput,
    ItemRef,
)
from server.knowledge.domain.kinds import github
from server.knowledge.domain.source_profile import (
    BACKPORT_RULES_MAX,
    BackportRule,
    SourceProfile,
    StoredProfile,
)
from server.knowledge.store.documents import DocumentRow
from tests.unit.source_profile_world import SOURCE, ProfileWorld
from tests.unit.source_profile_world import profile_world as profile_world  # the fixture
from tests.unit.test_item_links_write import Store
from tests.unit.test_item_links_write import links as links  # the fixture
from tests.unit.test_source_profile import _sampling, _ticket

GITHUB = dataclasses.replace(SOURCE, kind="github")
BRANCH: dict[str, Any] = {
    "name": "release-backport",
    "head_branch": r"backport/[^/]+/(?P<n>[0-9]+)",
    "labels": ["backport"],
    "reference": "head_branch",
}
TITLE: dict[str, Any] = {
    "name": "titled",
    "title": r"^Backport #(?P<n>[0-9]+)",
    "reference": "title",
}
TRUSTED = [{"id": "backports", "rule": github.BACKPORTS_RULE}]


def _uri(number: int) -> str:
    return f"github://acme/api/pull/{number}"


def _input(
    *rules: dict[str, Any],
    number: int = 12400,
    head: str = "backport/v2/12345",
    title: str = "Fix the export",
    labels: tuple[str, ...] = ("backport",),
    **keys: Any,
) -> DeriveInput:
    profile = SourceProfile.model_validate({"backports": list(rules), "trust": TRUSTED, **keys})
    uri = _uri(number)
    return DeriveInput(
        item=ItemRef("acme", "eng", uri, 1, "tickets"),
        owner_address=uri,
        title=f"#{number} {title}",
        text="",
        tags=tuple(f"label:{name}" for name in labels),
        metadata={github.HEAD_REF_KEY: head},
        profile=StoredProfile(profile),
        writer_is_sync=True,
    )


def _derive(inp: DeriveInput) -> Contribution:
    """The kind's own derive, built for the input's profile as a wave builds it."""
    return github.derive_extra(inp.profile.profile)(inp)


# ---- the link a rule gives ----


def test_a_head_branch_rule_links_the_pull_request_to_the_original_it_names() -> None:
    made = _derive(_input(BRANCH))
    (link,) = made.links
    assert (link.relation, link.from_address, link.to_address) == (
        "backport_of",
        _uri(12400),
        _uri(12345),
    )
    assert (link.basis, link.asserter) == (Basis.DECLARED, "field:backports")
    assert (link.authority, link.authority_rule) == (Authority.STRONG, "backports")
    assert made.counts == {}


def test_the_rule_needs_each_label_in_any_case_and_the_whole_head_branch() -> None:
    assert _derive(_input(BRANCH, labels=("Backport", "export"))).links
    assert _derive(_input(BRANCH, labels=("export",))).links == ()
    assert _derive(_input(BRANCH, head="x-backport/v2/12345")).links == ()
    # without the trust entry the link is a lead
    (lead,) = _derive(_input(BRANCH, trust=[])).links
    assert lead.authority == Authority.LEAD


def test_a_title_rule_reads_the_title_without_its_number() -> None:
    (link,) = _derive(_input(TITLE, title="Backport #12345 to v2")).links
    assert link.to_address == _uri(12345)
    # the `#<n> ` a document's title starts with is the pull request's own number
    own = {**TITLE, "title": r"^#(?P<n>[0-9]+)"}
    assert _derive(_input(own, title="Fix the export")).links == ()


@pytest.mark.parametrize(
    ("head", "count"),
    [
        ("backport/v2/12400", "backport_self"),
        ("backport/v2/12401", "backport_reference_invalid"),  # an original predates it
        ("backport/v2/12345678901", "backport_reference_invalid"),  # no pull number
        ("backport/v2/000", "backport_reference_invalid"),  # no pull request is 0
    ],
)
def test_a_number_that_is_no_earlier_pull_request_asserts_nothing_and_is_counted(
    head: str, count: str
) -> None:
    made = _derive(_input(BRANCH, head=head))
    assert made.links == () and made.counts == {count: 1}


def test_the_first_rule_that_matches_decides() -> None:
    later = {**TITLE, "title": r"^Fix the (?P<n>export)"}  # its group names no number
    assert _derive(_input(BRANCH, later)).links[0].to_address == _uri(12345)
    first = {**BRANCH, "name": "first", "head_branch": r"backport/(?P<n>v[0-9]+)/[0-9]+"}
    made = _derive(_input(first, BRANCH))
    assert made.links == () and made.counts == {"backport_reference_invalid": 1}


def test_no_backport_link_while_link_edges_is_off() -> None:
    assert _derive(_input(BRANCH, link_edges=False)).links == ()


def test_a_rule_this_build_cannot_compile_holds_its_link_and_no_later_rule_decides() -> None:
    """A rule a later build compiles may match: its asserter is held, so the stored
    link stays, and no later rule decides in its place."""
    # a lookahead, which RE2 does not run
    unloadable = {**BRANCH, "name": "later", "head_branch": r"backport/(?=v)[^/]+/(?P<n>[0-9]+)"}
    titled = _input(unloadable, TITLE, title="Backport #12345 to v2")
    made = _derive(titled)
    assert made.links == () and made.counts == {"backport_rule_unloadable": 1}
    assert made.held == {github.BACKPORT_ASSERTER}
    # one whose labels the pull request does not carry cannot match, so the next decides
    made = _derive(dataclasses.replace(titled, tags=()))
    assert made.links[0].to_address == _uri(12345) and made.held == frozenset()


def _compiled(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Each backport pattern compiled from now, with its thread, the cache emptied."""
    compiled: list[tuple[str, int]] = []
    real = reference_rules.compile_pattern

    def compile_pattern(pattern: str, **kw: Any) -> Any:
        compiled.append((pattern, threading.get_ident()))
        return real(pattern, **kw)

    monkeypatch.setattr(reference_rules, "compile_pattern", compile_pattern)
    github._backport_regex.cache_clear()
    return compiled


def test_a_rule_this_build_cannot_compile_is_compiled_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the cache keeps only the patterns that compile, so a stored rule this
    build cannot compile is compiled again at every derive wave."""
    compiled = _compiled(monkeypatch)
    later = {**BRANCH, "head_branch": r"backport/(?=v)[^/]+/(?P<n>[0-9]+)"}
    rules = [BackportRule.model_validate(later)]
    for _ in range(3):
        assert [c.patterns for c in github.compiled_backports(rules)] == [None]
    # a check refuses it from the cache as it does from its compile
    with pytest.raises(ValidationError) as e:
        github.check_backports(rules)
    assert e.value.extra["field"] == "profile.backports[0].head_branch"
    assert [pattern for pattern, _ in compiled] == [later["head_branch"]]


# ---- the checks an apply runs ----


def _refused(*rules: dict[str, Any]) -> ValidationError:
    with pytest.raises(ValidationError) as e:
        github.check_backports([BackportRule.model_validate(r) for r in rules])
    assert e.value.extra["reason"] == "backport_rule_invalid"
    return e.value


@pytest.mark.parametrize(
    ("rules", "field"),
    [
        ([BRANCH, BRANCH], "profile.backports[1].name"),
        ([{"name": "bare", "reference": "title"}], "profile.backports[0].head_branch"),
        ([{**BRANCH, "reference": "title"}], "profile.backports[0].reference"),
        (
            [BRANCH, TITLE, {**TITLE, "name": "broken", "title": "Backport (?P<n>[0-9]+"}],
            "profile.backports[2].title",
        ),
        # a lookahead, which RE2 does not run
        (
            [{**BRANCH, "head_branch": r"backport/(?=1)(?P<n>[0-9]+)"}],
            "profile.backports[0].head_branch",
        ),
        ([{**TITLE, "title": r"Backport #([0-9]+)"}], "profile.backports[0].title"),
    ],
)
def test_each_rule_a_derive_would_not_run_is_refused_naming_its_part(
    rules: list[dict[str, Any]], field: str
) -> None:
    assert _refused(*rules).extra["field"] == field


def test_a_pattern_the_rule_does_not_read_its_number_from_needs_no_group() -> None:
    both = {**BRANCH, "title": r"^Backport", "reference": "head_branch"}
    github.check_backports([BackportRule.model_validate(both)])


def test_a_profile_holds_at_most_its_bound_of_rules() -> None:
    rules = [{**BRANCH, "name": f"r{n}"} for n in range(BACKPORT_RULES_MAX + 1)]
    with pytest.raises(PydanticValidationError):
        SourceProfile.model_validate({"backports": rules})
    with pytest.raises(PydanticValidationError):
        BackportRule.model_validate({**BRANCH, "name": "Upper"})


def test_only_a_github_source_holds_backport_rules() -> None:
    p = SourceProfile.model_validate({"backports": [BRANCH]})
    with pytest.raises(ValidationError) as e:
        source_profile.validate_backports(p, "linear")
    assert (e.value.extra["reason"], e.value.extra["field"]) == (
        "backports_kind",
        "profile.backports",
    )
    # a change that does not send the rules is still refused on another kind
    with pytest.raises(ValidationError):
        source_profile.validate_backports(p, "linear", own=False)
    source_profile.validate_backports(p, "github")
    source_profile.validate_backports(SourceProfile(), "linear")


async def test_a_check_compiles_its_backport_rules_off_the_loop(
    profile_world: ProfileWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pattern the cache does not hold costs milliseconds to compile: a check of a
    change compiles it in a worker thread, never on the event loop."""
    compiled = _compiled(monkeypatch)
    p = SourceProfile.model_validate({"backports": [BRANCH, TITLE]})
    await source_profile.validate_all("acme", "eng", p, kind="github")
    assert sorted(pattern for pattern, _ in compiled) == sorted(
        [BRANCH["head_branch"], TITLE["title"]]
    )
    assert threading.get_ident() not in {thread for _, thread in compiled}


# ---- the stored rows and the gate ----


def test_a_profile_without_rules_stores_and_digests_as_one_before_them() -> None:
    p = SourceProfile.model_validate({"links": [{"id": "f", "field": "f", "relation": "fixes"}]})
    (row,) = [v for kind, _, v in profiles.encode(p, 1, extra={}) if kind == "profile"]
    assert "backports" not in row
    # neither key is digested while empty
    empty = ("backports", "unresolvable_schemes")
    before = {k: v for k, v in p.model_dump(mode="json").items() if k not in empty}
    assert profiles.digest(p) == profiles.sha256_value(before)
    held = p.model_copy(update={"backports": [BackportRule.model_validate(BRANCH)]})
    assert profiles.class_digests(held, ["links"]) != profiles.class_digests(p, ["links"])
    assert profiles.class_digests(held, ["facets"]) == profiles.class_digests(p, ["facets"])


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[int, bool]:
    open_at: dict[int, bool] = {}

    async def fleet_at(_: Any, migration: int) -> bool:
        return open_at.get(migration, False)

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return open_at


async def test_rules_are_stored_only_once_every_replica_runs_them(
    profile_world: ProfileWorld, fleet: dict[int, bool]
) -> None:
    profile_world.source = GITHUB
    sent = SourceProfile.model_validate({"backports": [BRANCH]})
    with pytest.raises(OverloadedError) as e:
        await source_profile.apply(GITHUB, sent)
    assert e.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert profile_world.rows == [] and profile_world.audits == []
    # a profile without them is not held back
    links = SourceProfile.model_validate({"link_edges": False})
    assert (await source_profile.apply(GITHUB, links)).changed
    fleet[github.GITHUB_LINKS_MIGRATION] = True
    answer = await source_profile.apply(GITHUB, sent)
    assert answer.changed
    assert profile_world.values()["p_profile"]["backports"] == [
        {**BRANCH, "title": None},
    ]
    back = profiles.decode(profile_world.live())
    assert back.profile.backports == sent.backports and back.profile.link_edges is False


async def test_an_edit_that_keeps_the_stored_rules_applies_while_the_fleet_is_behind(
    profile_world: ProfileWorld, fleet: dict[int, bool]
) -> None:
    """Fails when stored rules hold back every later edit of the source while a replica
    does not run them, although storing them again changes nothing for that replica."""
    profile_world.source = GITHUB
    profile_world.store(SourceProfile.model_validate({"backports": [BRANCH]}), 1)
    trust = SourceProfile.model_validate({"trust": TRUSTED})
    assert (await source_profile.apply(GITHUB, trust)).changed
    assert profile_world.values()["p_profile"]["backports"] == [{**BRANCH, "title": None}]
    # a change of the rules still waits for the fleet
    other = {**BRANCH, "name": "carried"}
    with pytest.raises(OverloadedError):
        await source_profile.apply(GITHUB, SourceProfile.model_validate({"backports": [other]}))


async def test_another_kind_s_apply_refuses_them(
    profile_world: ProfileWorld, fleet: dict[int, bool]
) -> None:
    fleet[github.GITHUB_LINKS_MIGRATION] = True
    with pytest.raises(ValidationError) as e:
        await source_profile.apply(SOURCE, SourceProfile.model_validate({"backports": [BRANCH]}))
    assert e.value.extra["reason"] == "backports_kind" and profile_world.rows == []


async def test_a_change_that_sends_no_rules_applies_beside_a_stored_one_it_cannot_compile(
    profile_world: ProfileWorld, fleet: dict[int, bool]
) -> None:
    """A stored rule this build cannot compile, as one a later build stored, is held by
    the derive: a change that does not send `backports` applies, and one that sends the
    rule is refused for it."""
    fleet[github.GITHUB_LINKS_MIGRATION] = True
    profile_world.source = GITHUB
    # a lookahead, which RE2 does not run
    later = {**BRANCH, "head_branch": r"backport/(?=v)[^/]+/(?P<n>[0-9]+)"}
    profile_world.store(SourceProfile.model_validate({"backports": [later]}), 1)
    trust = SourceProfile.model_validate({"trust": TRUSTED})
    assert (await source_profile.apply(GITHUB, trust)).changed
    assert profile_world.values()["p_profile"]["backports"] == [{**later, "title": None}]
    with pytest.raises(ValidationError) as e:
        await source_profile.apply(GITHUB, SourceProfile.model_validate({"backports": [later]}))
    assert (e.value.extra["reason"], e.value.extra["field"]) == (
        "backport_rule_invalid",
        "profile.backports[0].head_branch",
    )


async def test_a_dry_run_shows_the_backport_link_a_change_would_make(
    profile_world: ProfileWorld,
    links: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def opened(_: int) -> bool:
        return True

    monkeypatch.setattr(source_profile.instances, "fleet_state_cached", opened)
    profile_world.source = GITHUB
    facts = {"source_kind": "github", github.HEAD_REF_KEY: "backport/v2/12345"}
    row: DocumentRow = _ticket(_uri(12400), "Carries the export fix.", **facts)
    row = row.model_copy(update={"tags": ["source:tickets", "label:backport"]})
    _sampling(monkeypatch, [row])
    got = await source_profile.preview(
        GITHUB, SourceProfile.model_validate({"backports": [BRANCH]})
    )
    (item,) = got.items
    assert ("field:backports", "backport_of", _uri(12400), _uri(12345)) in {
        (a.asserter, a.relation, a.from_, a.to) for a in item.added
    }
    assert links.calls == [] and profile_world.rows == []
    assert json.loads(got.model_dump_json())["items"][0]["source_uri"] == _uri(12400)


async def test_a_dry_run_while_the_fleet_cannot_be_read_is_refused(
    profile_world: ProfileWorld,
    links: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unread(_: int) -> None:
        return None

    monkeypatch.setattr(source_profile.instances, "fleet_state_cached", unread)
    profile_world.source = GITHUB
    _sampling(monkeypatch, [])
    with pytest.raises(OverloadedError) as e:
        await source_profile.preview(GITHUB, SourceProfile.model_validate({"backports": [BRANCH]}))
    assert e.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}


async def test_a_dry_run_of_changed_rules_before_the_gate_is_refused(
    profile_world: ProfileWorld,
    links: Store,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a dry run of new backport rules before every replica runs them answers
    with the rules added and none of their links, while its apply answers 503. A dry run
    that keeps or removes the stored rules is answered."""

    async def shut(_: int) -> bool:
        return False

    monkeypatch.setattr(source_profile.instances, "fleet_state_cached", shut)
    profile_world.source = GITHUB
    _sampling(monkeypatch, [])
    sent = SourceProfile.model_validate({"backports": [BRANCH]})
    with pytest.raises(OverloadedError) as e:
        await source_profile.preview(GITHUB, sent)
    assert e.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    profile_world.store(sent, 1)
    for kept in (
        SourceProfile.model_validate({"trust": TRUSTED}),
        SourceProfile.model_validate({"backports": []}),
    ):
        assert (await source_profile.preview(GITHUB, kept)).items == []
    other = {**BRANCH, "name": "carried"}
    with pytest.raises(OverloadedError):
        await source_profile.preview(GITHUB, SourceProfile.model_validate({"backports": [other]}))


async def test_an_add_checks_its_rules_under_the_kind_it_stores_before_the_gate(
    profile_world: ProfileWorld, fleet: dict[int, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An add checks its backport rules under the kind it stores, lower-cased, before it
    waits for every replica to run them: another kind's add is refused 422 before and
    after the rollout, a github add waits (503) until then, and its dry run does not.
    None stores a source while it is refused."""
    added: list[str] = []

    async def add(input: KnowledgeSourceAddInput) -> KnowledgeSourceAddOutput:
        added.append(input.kind)
        return KnowledgeSourceAddOutput(name=input.name, kind=input.kind, namespace=input.namespace)

    monkeypatch.setattr(sources, "_add", add)

    def adding(kind: str, **fields: Any) -> KnowledgeSourceAddInput:
        base = {"org": "acme", "namespace": "eng", "name": "api", "kind": kind}
        return KnowledgeSourceAddInput.model_validate(
            base | {"profile": {"backports": [BRANCH]}} | fields
        )

    for opened in (False, True):
        fleet[github.GITHUB_LINKS_MIGRATION] = opened
        with pytest.raises(ValidationError) as refused:
            await sources.handle_knowledge_source_add(adding("linear"))
        assert refused.value.extra["reason"] == "backports_kind"
    fleet[github.GITHUB_LINKS_MIGRATION] = False
    with pytest.raises(OverloadedError) as waits:
        await sources.handle_knowledge_source_add(adding(" GitHub "))
    assert waits.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
    assert added == [] and profile_world.rows == []
    dry = await sources.handle_knowledge_source_add(adding(" GitHub ", dry_run=True))
    assert dry.profile is None and added == [" GitHub "] and profile_world.rows == []
