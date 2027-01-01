"""The facts a `github` source stores of its issues and pull requests, and the links and
aliases a derive makes of them (server/knowledge/domain/kinds/github.py and
github_pulls.py): the issues a pull request closes and its commits, an issue's duplicate
marks and the pull requests that close it, the kind's default link rules and their gate,
and the commit aliases only a sync's pull request asserts. Defects these fail on: a
cross-repository reference read as one of the item's own repository, a pull request
closed unmerged that still closes an issue, an unmark that
leaves its link, a commit list that loses the merge commit to the cap, a default rule
applied before every replica runs it, a derive while the fleet cannot be read that
retracts what the open gate wrote, backport rules that move the class digests before the
gate, a default trust entry left behind by the rule it named, a default field rule whose
id a shipped extractor takes or that stays beside an extractor of the source's own of
its id, a backport rule this build cannot compile that retracts its stored link, a commit
bound read off the event loop, and a commit alias from a copy no sync wrote. Every
repository, issue, pull request and commit is made up here."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from server.knowledge.app import item_links_write, key_outputs, source_profile
from server.knowledge.domain import extraction, reference_rules
from server.knowledge.domain.item_links import (
    AliasReason,
    Authority,
    Contribution,
    DeriveInput,
    ItemRef,
)
from server.knowledge.domain.kinds import github, github_pulls
from server.knowledge.domain.kinds.issues import IgnoreLists, compose_issue
from server.knowledge.domain.source_fields import DOCUMENT_ID_KEY
from server.knowledge.domain.source_profile import (
    SourceProfile,
    StoredProfile,
    class_digests,
    with_defaults,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from tests.unit.source_profile_world import SOURCE, ProfileWorld
from tests.unit.source_profile_world import profile_world as profile_world  # the fixture
from tests.unit.test_item_links_write import NS, ORG, Store, doc, stored
from tests.unit.test_item_links_write import links as links  # the fixture
from tests.unit.test_source_profile import _rows as _profile_rows
from tests.unit.test_source_profile import _sampling, _ticket

REPO = "acme/api"
PULL = "github://acme/api/pull/12"
ISSUE = "github://acme/api/issues/3"
MERGE, HEAD, FIRST, SECOND = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
GITHUB_SOURCE = dataclasses.replace(SOURCE, kind="github")


def _ref(name: str, number: int, kind: str = "Issue") -> dict[str, Any]:
    return {"__typename": kind, "number": number, "repository": {"nameWithOwner": name}}


def _pull_node(**kw: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": "PR_kwDOAcme12",
        "number": 12,
        "title": "Retry the export on a timeout",
        "body": "The export now retries twice.",
        "url": "https://github.com/acme/api/pull/12",
        "state": "OPEN",
        "isDraft": False,
        "createdAt": "2026-03-01T09:00:00Z",
        "updatedAt": "2026-03-01T11:00:00Z",
        "mergedAt": None,
        "baseRefName": "main",
        "headRefName": "export-retry",
        "mergeCommit": None,
        "author": {"__typename": "User", "login": "ana", "databaseId": 501},
        "labels": {"nodes": []},
        "reviews": {"totalCount": 0, "nodes": []},
        "comments": {"totalCount": 0, "nodes": []},
    }
    return node | kw


def _commits(*oids: str, total: int | None = None) -> dict[str, Any]:
    """A commits connection read oldest first."""
    nodes = [{"commit": {"oid": oid}} for oid in oids]
    return {"totalCount": len(oids) if total is None else total, "nodes": nodes}


# ---- what a pull request's document stores ----


def test_the_commits_are_the_merge_and_head_commits_then_the_rest_newest_first() -> None:
    node = _pull_node(
        state="MERGED",
        mergedAt="2026-03-02T08:00:00Z",
        mergeCommit={"oid": MERGE.upper()},
        headRefOid=HEAD,
        commits=_commits(FIRST, "not-a-hash", SECOND, HEAD),
    )
    d = github_pulls.detail_of(node)
    assert d.commits == (HEAD, SECOND, "not-a-hash", FIRST)  # newest first, as read
    facts = github_pulls.change_facts(d, commits_max=250)
    # each once, lower-cased, and only a full hash
    assert facts == {github.COMMITS_KEY: [MERGE, HEAD, SECOND, FIRST]}


def test_the_cap_keeps_the_merge_and_head_commits_and_counts_the_rest() -> None:
    node = _pull_node(
        mergeCommit={"oid": MERGE},
        headRefOid=HEAD,
        # the read left out the two oldest of six
        commits=_commits(FIRST, SECOND, "e" * 40, HEAD, total=6),
    )
    facts = github_pulls.change_facts(github_pulls.detail_of(node), commits_max=2)
    assert facts[github.COMMITS_KEY] == [MERGE, HEAD]
    # past the cap: the two older read ones, and the two the read left out
    assert facts[github.COMMITS_OMITTED_KEY] == 3 + 2


def test_a_closed_issue_keeps_its_own_repository() -> None:
    closing = [
        _ref("Acme/API", 3),
        _ref("globex/web", 3),
        _ref("acme/api", 3),  # the same issue twice
        _ref("acme/api", 0),  # no number
        {"number": 9},  # no repository
    ]
    node = _pull_node(closingIssuesReferences={"nodes": closing})
    d = github_pulls.detail_of(node)
    assert d.closes == (ISSUE, "github://globex/web/issues/3")
    assert github_pulls.change_facts(d, commits_max=250) == {github.CLOSES_KEY: list(d.closes)}
    # One that states neither stores neither key.
    assert github_pulls.change_facts(github_pulls.detail_of(_pull_node()), commits_max=250) == {}


@pytest.mark.parametrize(
    ("state", "closes"), [("OPEN", [ISSUE]), ("MERGED", [ISSUE]), ("CLOSED", None)]
)
def test_a_pull_request_closed_unmerged_closes_nothing(
    state: str, closes: list[str] | None
) -> None:
    node = _pull_node(state=state, closingIssuesReferences={"nodes": [_ref(REPO, 3)]})
    facts = github_pulls.change_facts(github_pulls.detail_of(node), commits_max=250)
    assert facts.get(github.CLOSES_KEY) == closes


def test_the_document_stores_the_facts_with_its_own() -> None:
    node = _pull_node(headRefOid=HEAD, closingIssuesReferences={"nodes": [_ref(REPO, 3)]})
    d = github_pulls.detail_of(node)
    composed = compose_issue(
        github_pulls.pull_record_of(d, REPO), IgnoreLists(), store_kind="github"
    )
    assert composed is not None
    doc_ = github_pulls.pull_document(d, composed, REPO, revision="r", commits_max=250)
    assert doc_.metadata[github.CLOSES_KEY] == [ISSUE]
    assert doc_.metadata[github.COMMITS_KEY] == [HEAD]
    assert doc_.metadata[github.HEAD_REF_KEY] == "export-retry"
    assert json.loads(json.dumps(doc_.metadata)) == doc_.metadata  # a JSON array each


# ---- what an issue's document stores ----


def _event(
    kind: str,
    minute: int,
    of: tuple[str, int],
    *,
    dup: tuple[str, int] = (REPO, 3),
    typed: str = "Issue",
) -> dict[str, Any]:
    return {
        "__typename": f"{kind}AsDuplicateEvent",
        "createdAt": f"2026-03-01T10:{minute:02d}:00Z",
        "duplicate": _ref(*dup),
        "canonical": _ref(*of, kind=typed),
    }


def _targets(events: list[dict[str, Any]], reason: str = "duplicate") -> list[str]:
    return github.duplicate_targets(events, reason=reason, full_name=REPO, number=3)


def test_a_duplicate_mark_names_the_item_kept_until_it_is_taken_back() -> None:
    marked = _event("Marked", 1, (REPO, 1))
    assert _targets([marked]) == ["github://acme/api/issues/1"]
    # unmarked later, in any order of the list: the latest event decides
    unmarked = _event("Unmarked", 2, (REPO, 1))
    assert _targets([unmarked, marked]) == []
    assert _targets([marked, unmarked, _event("Marked", 3, (REPO, 1))]) == [
        "github://acme/api/issues/1"
    ]
    # a pull request kept, and one of another repository, by their own addresses
    kept = [
        _event("Marked", 1, ("globex/web", 1)),
        _event("Marked", 2, (REPO, 9), typed="PullRequest"),
    ]
    assert _targets(kept) == ["github://acme/api/pull/9", "github://globex/web/issues/1"]


def test_a_mark_counts_only_while_the_issue_is_closed_as_a_duplicate_and_only_its_own() -> None:
    marked = _event("Marked", 1, (REPO, 1))
    assert _targets([marked], reason="completed") == []
    assert _targets([marked], reason="") == []
    # a mark of another issue as a duplicate of this one says nothing of this one
    assert _targets([_event("Marked", 1, (REPO, 1), dup=(REPO, 4))]) == []
    # a canonical of another type is no item
    assert _targets([_event("Marked", 1, (REPO, 1), typed="Discussion")]) == []
    many = [_event("Marked", n, (REPO, 10 + n)) for n in range(7)]
    assert len(_targets(many)) == github.DUPLICATE_TARGETS_MAX


def test_the_issue_facts_are_its_duplicate_targets_and_the_pulls_that_close_it() -> None:
    entry = {"number": 3, "state_reason": "duplicate"}
    node = {
        "timelineItems": {"nodes": [_event("Marked", 1, (REPO, 1))]},
        "closedByPullRequestsReferences": {
            "totalCount": 4,
            "nodes": [
                {**_ref("globex/web", 7), "state": "OPEN"},
                {**_ref(REPO, 12), "state": "MERGED"},
                # closed unmerged: it closes nothing
                {**_ref(REPO, 13), "state": github.CLOSED_UNMERGED},
            ],
        },
    }
    assert github.issue_facts(entry, node, REPO) == {
        github.DUPLICATE_OF_KEY: ["github://acme/api/issues/1"],
        github.CLOSED_BY_KEY: [PULL, "github://globex/web/pull/7"],
    }
    # neither asked, or neither with a value: no key
    assert github.issue_facts(entry, {}, REPO) == {}
    empty = {"timelineItems": {"nodes": []}, "closedByPullRequestsReferences": {"nodes": []}}
    assert github.issue_facts(entry, empty, REPO) == {}


def test_an_issue_s_document_stores_its_facts_beside_its_node_id() -> None:
    entry = {
        "number": 3,
        "node_id": "I_kwDOAcme3",
        "title": "Exports time out",
        "html_url": "https://github.com/acme/api/issues/3",
        "state": "closed",
        "state_reason": "completed",
        "labels": [],
        "user": {"login": "ana", "id": 501, "type": "User"},
        "body": "Exports time out past a minute.",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-02-03T04:05:06Z",
    }
    composed = compose_issue(github.record_of(entry, [], REPO), IgnoreLists(), store_kind="github")
    assert composed is not None
    facts = {github.CLOSED_BY_KEY: [PULL]}
    made = github.document(entry, composed, REPO, digest="", facts=facts)
    assert made.metadata == {DOCUMENT_ID_KEY: "I_kwDOAcme3", github.CLOSED_BY_KEY: [PULL]}


# ---- the kind's default rules ----


def test_the_default_link_rules_validate_and_name_their_facts() -> None:
    p = SourceProfile.model_validate(github.DEFAULT_PROFILE.model_dump(mode="json"))
    assert [(r.id, r.field, r.relation) for r in p.links] == [
        ("closes", github.CLOSES_KEY, "fixes"),
        ("closed_by", github.CLOSED_BY_KEY, "fixed_by"),
        ("duplicate_of", github.DUPLICATE_OF_KEY, "duplicate_of"),
    ]
    assert [(t.id, t.rule) for t in p.trust] == [
        ("closes", "closes"),
        ("closed_by", "closed_by"),
        ("duplicate_of", "duplicate_of"),
        ("backports", github.BACKPORTS_RULE),
    ]
    assert [e.model_dump() for e in p.extractors] == [{"default": "commit_references"}]
    assert p.backports == []


def test_no_shipped_extractor_takes_the_id_of_a_default_field_rule_or_trust_entry() -> None:
    """A source's extractor replaces the default rule and drops the default trust entry
    of its id, so a shared id would leave the default field rule's links leads."""
    shipped = {r.id for r in reference_rules.default_rules()}
    p = github.DEFAULT_PROFILE
    assert shipped.isdisjoint({r.id for r in p.links})
    assert shipped.isdisjoint({t.id for t in p.trust} | {t.rule for t in p.trust})


def test_the_default_container_reads_an_issue_s_and_a_pull_request_s_repository() -> None:
    rule = github.DEFAULT_PROFILE.container
    assert rule is not None
    spec = extraction.container_of(rule.pattern, rule.prefix)
    for uri in (PULL, "github://acme/api/issues/12"):
        found = spec.regex.fullmatch(uri)
        assert found is not None and (found["owner"], found["repo"]) == ("acme", "api")
    assert spec.regex.fullmatch("github://acme/api/commit/" + MERGE) is None


def test_the_commit_extractor_matches_only_a_full_hash() -> None:
    rule = reference_rules.default_rule("commit_references")
    regex = reference_rules.compile_pattern(rule.pattern, where="pattern")
    assert regex.search(f"Fixed in {MERGE}.")["sha"] == MERGE
    assert regex.search(f"Fixed in {MERGE[:39]}.") is None
    assert regex.search(f"Fixed in {MERGE}0.") is None
    assert rule.address is not None and rule.address.context == "container"


def _own(**keys: Any) -> StoredProfile:
    return StoredProfile(SourceProfile.model_validate(keys), version=2)


def test_the_default_link_rules_follow_the_source_s_own_unless_it_states_their_id() -> None:
    own_rule = {"id": "closed_by", "field": "closers", "relation": "fixed_by"}
    team = {"id": "team", "field": "team", "relation": "references"}
    merged = with_defaults(
        _own(links=[team, own_rule], trust=[{"id": "ada", "author": "ada"}]),
        github.DEFAULT_PROFILE,
        links=True,
    )
    p = merged.profile
    assert [r.id for r in p.links] == ["team", "closed_by", "closes", "duplicate_of"]
    assert p.links[1].field == "closers"  # the source's own rule of that id
    # the default trust entry of the rule it replaced goes with that rule
    assert [t.id for t in p.trust] == ["ada", "closes", "duplicate_of", "backports"]
    assert [e.model_dump() for e in p.extractors] == [{"default": "commit_references"}]
    assert p.container == github.DEFAULT_PROFILE.container
    # A source's own container rule is its own.
    container = {"pattern": r"^github://(?P<org>[^/]+)/", "prefix": "github://{org}/"}
    assert with_defaults(
        _own(container=container), github.DEFAULT_PROFILE, links=True
    ).profile.container == (SourceProfile.model_validate({"container": container}).container)
    # Without `links` only the facet rules apply, and the links digest stays the source's.
    facets_only = with_defaults(_own(links=[team]), github.DEFAULT_PROFILE, links=False).profile
    assert [r.id for r in facets_only.links] == ["team"] and facets_only.container is None
    assert facets_only.facets and not facets_only.extractors
    assert class_digests(facets_only, ["links"]) == class_digests(
        _own(links=[team]).profile, ["links"]
    )
    assert class_digests(p, ["links"]) != class_digests(facets_only, ["links"])


def test_a_source_s_own_extractor_replaces_the_default_field_rule_of_its_id() -> None:
    """One id names one origin: an extractor of the source's own that takes a default
    field rule's id replaces it, with its trust entry, as a field rule of its own does."""
    own = {
        "id": "duplicate_of",
        "pattern": r"\bduplicate of #(?P<n>[0-9]+)",
        "address": {"template": "github://acme/api/issues/{n}", "context": "none"},
        "output": [{"type": "link", "relation": "duplicate_of"}],
    }
    p = with_defaults(_own(extractors=[own]), github.DEFAULT_PROFILE, links=True).profile
    assert [r.id for r in p.links] == ["closes", "closed_by"]
    assert [e.id for e in p.extractors] == ["duplicate_of", "commit_references"]
    assert "duplicate_of" not in {t.id for t in p.trust}
    # and a field rule of its own takes a default extractor's id the same way
    field_rule = {"id": "commit_references", "field": "shas", "relation": "references"}
    p = with_defaults(_own(links=[field_rule]), github.DEFAULT_PROFILE, links=True).profile
    assert p.extractors == [] and [r.id for r in p.links][0] == "commit_references"


def test_a_source_s_own_rule_named_for_the_backport_entry_leaves_backport_links_leads() -> None:
    own = {"id": "backports", "field": "carried", "relation": "references"}
    p = with_defaults(_own(links=[own]), github.DEFAULT_PROFILE, links=True).profile
    assert "backports" not in {t.id for t in p.trust}
    # a trust entry of its own with that id states what is strong
    trusted = _own(links=[own], trust=[{"id": "backports", "rule": "backports"}])
    p = with_defaults(trusted, github.DEFAULT_PROFILE, links=True).profile
    assert [t.id for t in p.trust].count("backports") == 1


type Gate = dict[int, bool | None]


@pytest.fixture
def gate(monkeypatch: pytest.MonkeyPatch) -> Gate:
    """The fleet's answer by migration, closed until a test opens it; None: unread."""
    open_at: Gate = {}

    async def fleet_state_cached(migration: int) -> bool | None:
        return open_at.get(migration, False)

    monkeypatch.setattr(source_profile.instances, "fleet_state_cached", fleet_state_cached)
    return open_at


async def test_a_derive_applies_the_default_link_rules_only_once_the_fleet_runs_them(
    gate: Gate,
) -> None:
    empty = StoredProfile(SourceProfile())
    assert await source_profile.kind_gate("github") is False
    closed = source_profile.kind_rules(empty, "github", links=False)
    assert closed.applied.profile.links == [] and closed.applied.profile.facets  # facets apply
    assert closed.derive is None
    gate[github.GITHUB_LINKS_MIGRATION] = True
    assert await source_profile.kind_gate("github") is True
    opened = source_profile.kind_rules(empty, "github", links=True)
    assert [r.id for r in opened.applied.profile.links][0] == "closes"
    # the kind's own derive: a synced pull request's commits are its aliases
    assert opened.derive is not None
    (alias,) = opened.derive(_input(**{github.COMMITS_KEY: [MERGE]})).aliases
    assert (alias.alias_address, alias.canonical_address) == (
        github.commit_address(REPO, MERGE),
        PULL,
    )
    gate[github.GITHUB_LINKS_MIGRATION] = None
    assert await source_profile.kind_gate("github") is None
    # A kind with no gate reads open, and one with no rules of its own takes none.
    assert await source_profile.kind_gate("gdrive") is True
    assert source_profile.kind_rules(empty, "gdrive", links=True) == source_profile.KindRules(empty)


def test_while_the_gate_reads_closed_stored_backport_rules_digest_as_before_them() -> None:
    rule = {"name": "carried", "head_branch": r"backport/(?P<n>[0-9]+)", "reference": "head_branch"}
    held = _own(backports=[rule])
    classes = item_links_write.derive_classes()
    closed = source_profile.applied_profile(held, "github", links=False).profile
    before = source_profile.applied_profile(_own(), "github", links=False).profile
    assert closed.backports == [] and class_digests(closed, classes) == class_digests(
        before, classes
    )
    opened = source_profile.applied_profile(held, "github", links=True).profile
    assert opened.backports == held.profile.backports


def test_a_digest_read_applies_the_profile_a_derive_does_and_compiles_no_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rule = {"name": "carried", "head_branch": r"backport/(?P<n>[0-9]+)", "reference": "head_branch"}
    held = _own(backports=[rule])
    compiled: list[int] = []
    real = github.compiled_backports

    def counted(rules: Any) -> Any:
        compiled.append(len(rules))
        return real(rules)

    monkeypatch.setattr(github, "compiled_backports", counted)
    for opened in (False, True):
        applied = source_profile.applied_profile(held, "github", links=opened)
        assert compiled == []
        assert applied == source_profile.kind_rules(held, "github", links=opened).applied
    # only the derive a wave runs compiles the rules
    assert compiled == [1]


async def test_a_dry_run_keys_under_the_source_s_own_profile(
    profile_world: ProfileWorld, links: Store, gate: Gate, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write keys its chunks under the source's own profile (`key_outputs.key_profile`),
    so the dry run's key step reads no default container rule, while its derive does."""
    gate[github.GITHUB_LINKS_MIGRATION] = True
    profile_world.source = GITHUB_SOURCE
    matched: list[Any] = []
    real = key_outputs.rows_matcher

    def rows_matcher(stored: StoredProfile, rows: Any) -> Any:
        matched.append(stored.profile.container)
        return real(stored, rows)

    monkeypatch.setattr(key_outputs, "rows_matcher", rows_matcher)
    _sampling(monkeypatch, [_ticket(ISSUE, "The export failed with error 62.")])
    keyed = {
        "id": "error_codes",
        "pattern": r"\berror (?P<code>[0-9]{1,4})\b",
        "address": {"template": "https://errors.example.com/{code}", "context": "none"},
        "output": [{"type": "key", "kind": "error_code", "capture": "code"}],
    }
    got = await source_profile.preview(
        GITHUB_SOURCE, SourceProfile.model_validate({"extractors": [keyed]})
    )
    (item,) = got.items
    assert matched == [None] and [k.value for k in item.keys or ()] == ["62"]


# ---- the kind's own derive ----


def _input(uri: str = PULL, *, sync: bool = True, **metadata: Any) -> DeriveInput:
    return DeriveInput(
        item=ItemRef(ORG, NS, uri, 1, "repos"),
        owner_address=uri,
        title="#12 Retry the export on a timeout",
        text="The export now retries twice.",
        tags=(),
        metadata=metadata,
        profile=StoredProfile(SourceProfile()),
        writer_is_sync=sync,
    )


def _derive(inp: DeriveInput) -> Contribution:
    """The kind's own derive, built for the input's profile as a wave builds it."""
    return github.derive_extra(inp.profile.profile)(inp)


def test_a_synced_pull_request_aliases_its_commits_to_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "knowledge_change_alias_commits_max", 2)
    listed = [MERGE, "NOT-A-HASH", HEAD, FIRST]
    made = _derive(_input(**{github.COMMITS_KEY: listed, github.COMMITS_OMITTED_KEY: 4}))
    assert [(a.alias_address, a.canonical_address, a.reason) for a in made.aliases] == [
        (github.commit_address(REPO, MERGE), PULL, AliasReason.EXTERNAL_KEY),
        (github.commit_address(REPO, HEAD), PULL, AliasReason.EXTERNAL_KEY),
    ]
    # the cap applies again to what was stored, beside what the write left out
    assert made.counts == {"commits_omitted": 1 + 4}
    assert made.links == ()


def test_the_derive_reads_its_commit_bound_when_it_is_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It runs beside the contributors, off the event loop, reading only its input: the
    setting is read on the loop, when a wave builds it."""
    monkeypatch.setattr(settings, "knowledge_change_alias_commits_max", 2)
    derive = github.derive_extra(SourceProfile())
    monkeypatch.setattr(settings, "knowledge_change_alias_commits_max", 1)
    made = derive(_input(**{github.COMMITS_KEY: [MERGE, HEAD, FIRST]}))
    assert len(made.aliases) == 2 and made.counts == {"commits_omitted": 1}


def test_no_other_writer_and_no_issue_claims_a_commit() -> None:
    commits = {github.COMMITS_KEY: [MERGE]}
    assert _derive(_input(sync=False, **commits)) == Contribution()
    assert _derive(_input(ISSUE, **commits)) == Contribution()
    assert _derive(_input("https://example.com/acme/12", **commits)) == Contribution()


# ---- a derive of the stored copies ----


def _copy(uri: str, *, actor: str | None = None, content: str = "text", **facts: Any) -> Any:
    row = doc(uri, content=content, tags=("source:repos",))
    update: dict[str, Any] = {"metadata": json.dumps({"source_kind": "github", **facts})}
    if actor is not None:
        update["actor"] = actor
    return row.model_copy(update=update)


def _register(store: Store) -> None:
    store.registered[(NS, "repos")] = "id-repos"


async def test_a_derive_links_a_pull_request_to_the_issue_it_closes_from_both_sides(
    links: Store, gate: Gate
) -> None:
    _register(links)
    gate[github.GITHUB_LINKS_MIGRATION] = True
    pull = _copy(PULL, **{github.CLOSES_KEY: [ISSUE], github.COMMITS_KEY: [MERGE]})
    issue = _copy(
        ISSUE,
        content=f"Fixed by {MERGE}.",
        **{github.CLOSED_BY_KEY: [PULL], github.DUPLICATE_OF_KEY: ["github://acme/api/issues/1"]},
    )
    await item_links_write.on_wave([stored(pull), stored(issue)])
    closes = links.live(PULL)[("field:source_closes", "fixes", ISSUE)]
    assert (closes["from_address"], closes["authority"]) == (PULL, Authority.STRONG.value)
    # the issue's own row of the same link: `fixed_by` is stored as `fixes`, ends swapped
    closed_by = links.live(ISSUE)[("field:source_closed_by", "fixes", ISSUE)]
    assert (closed_by["from_address"], closed_by["authority"]) == (PULL, Authority.STRONG.value)
    duplicate = links.live(ISSUE)[
        ("field:source_duplicate_of", "duplicate_of", "github://acme/api/issues/1")
    ]
    assert duplicate["authority"] == Authority.STRONG.value
    # the issue names the merge commit; the pull request holds that commit's alias
    commit = github.commit_address(REPO, MERGE)
    assert ("extractor:repos/commit_references@1", "references", commit) in links.live(ISSUE)
    assert links.live_alias_reasons(PULL)[commit] == AliasReason.EXTERNAL_KEY.value


async def test_a_pull_request_naming_its_own_commit_stores_no_link_to_itself(
    links: Store, gate: Gate
) -> None:
    """Fails when a merged pull request's text, whose head line names its merge commit,
    stores a `references` link from the pull request to the commit its own alias names it
    by: a link from the item to itself."""
    _register(links)
    gate[github.GITHUB_LINKS_MIGRATION] = True
    content = f"Merge commit: {MERGE}\n\nReverts {FIRST}."
    await item_links_write.on_wave(
        [stored(_copy(PULL, content=content, **{github.COMMITS_KEY: [MERGE]}))]
    )
    own, other = github.commit_address(REPO, MERGE), github.commit_address(REPO, FIRST)
    assert [to for _, relation, to in links.live(PULL) if relation == "references"] == [other]
    assert links.live_alias_reasons(PULL)[own] == AliasReason.EXTERNAL_KEY.value
    record = links.record(PULL)
    assert record is not None and record["counts"].get("self_link") == 1


async def test_naming_the_shipped_closing_extractor_keeps_the_closing_links_strong(
    links: Store, gate: Gate
) -> None:
    """The shipped `closing_references` extractor reads an item's text, the kind's rule of
    the issues a pull request closes reads its facts: a source that runs the extractor
    keeps that rule and its trust entry, so the pull request's link stays strong."""
    _register(links)
    gate[github.GITHUB_LINKS_MIGRATION] = True
    own = SourceProfile.model_validate({"extractors": [{"default": "closing_references"}]})
    links.profiles = [
        {"namespace": NS, "source_name": "repos", "source_id": "id-repos", **row}
        for row in _profile_rows(own)
    ]
    await item_links_write.on_wave([stored(_copy(PULL, **{github.CLOSES_KEY: [ISSUE]}))])
    closes = links.live(PULL)[("field:source_closes", "fixes", ISSUE)]
    assert closes["authority"] == Authority.STRONG.value


async def test_a_backport_rule_this_build_cannot_compile_keeps_the_stored_link(
    links: Store, gate: Gate
) -> None:
    """A rule a later build compiles may still match: the link it gave stays as stored,
    as the links of an extractor this build does not run do."""
    _register(links)
    gate[github.GITHUB_LINKS_MIGRATION] = True
    rule = {
        "name": "carried",
        "head_branch": r"backport/[^/]+/(?P<n>[0-9]+)",
        "reference": "head_branch",
    }

    def profile(version: int, *rules: dict[str, Any]) -> None:
        own = SourceProfile.model_validate({"backports": list(rules)})
        links.profiles = [
            {"namespace": NS, "source_name": "repos", "source_id": "id-repos", **row}
            for row in _profile_rows(own, version)
        ]

    profile(1, rule)
    pull = _copy(PULL, **{github.HEAD_REF_KEY: "backport/v2/7"})
    await item_links_write.on_wave([stored(pull)])
    key = (github.BACKPORT_ASSERTER, "backport_of", "github://acme/api/pull/7")
    assert key in links.live(PULL)
    # a lookahead, which RE2 does not run
    profile(2, {**rule, "head_branch": r"backport/(?=v)[^/]+/(?P<n>[0-9]+)"})
    again = pull.model_copy(update={"revision": 2, "version": pull.version + 1})
    await item_links_write.on_wave([stored(again, pull)])
    assert key in links.live(PULL)


async def test_before_the_fleet_runs_them_a_derive_makes_none_of_these(
    links: Store, gate: Gate
) -> None:
    _register(links)
    pull = _copy(PULL, **{github.CLOSES_KEY: [ISSUE], github.COMMITS_KEY: [MERGE]})
    await item_links_write.on_wave([stored(pull)])
    assert links.live(PULL) == {}
    assert github.commit_address(REPO, MERGE) not in links.live_alias_reasons(PULL)


async def test_a_copy_no_sync_wrote_aliases_no_commit(links: Store, gate: Gate) -> None:
    _register(links)
    gate[github.GITHUB_LINKS_MIGRATION] = True
    pull = _copy(PULL, actor="ops@example.com", **{github.COMMITS_KEY: [MERGE]})
    await item_links_write.on_wave([stored(pull)])
    assert github.commit_address(REPO, MERGE) not in links.live_alias_reasons(PULL)


async def test_a_wave_while_the_gate_cannot_be_read_keeps_the_links_and_aliases(
    links: Store, gate: Gate
) -> None:
    _register(links)
    gate[github.GITHUB_LINKS_MIGRATION] = True
    pull = _copy(PULL, **{github.CLOSES_KEY: [ISSUE], github.COMMITS_KEY: [MERGE]})
    await item_links_write.on_wave([stored(pull)])
    held, aliased = links.live(PULL), links.live_alias_reasons(PULL)
    assert ("field:source_closes", "fixes", ISSUE) in held
    assert github.commit_address(REPO, MERGE) in aliased
    record = links.record(PULL)
    assert record is not None and record["state"] == "current"
    # The fleet cannot be read: the next wave of the pull request derives nothing, so
    # neither answer's rules retract the other's, and its record reads pending.
    gate[github.GITHUB_LINKS_MIGRATION] = None
    again = pull.model_copy(update={"revision": 2, "version": pull.version + 1})
    await item_links_write.on_wave([stored(again, pull)])
    assert links.live(PULL) == held and links.live_alias_reasons(PULL) == aliased
    record = links.record(PULL)
    assert record is not None and record["state"] == "pending"
    # once it reads again, the derive brings the record current at the same rows
    gate[github.GITHUB_LINKS_MIGRATION] = True
    await item_links_write.on_wave([stored(again, pull)])
    assert links.live(PULL).keys() == held.keys() and links.live_alias_reasons(PULL) == aliased
    record = links.record(PULL)
    assert record is not None and record["state"] == "current"


async def test_behind_marks_no_copy_while_the_gate_cannot_be_read(links: Store, gate: Gate) -> None:
    _register(links)
    gate[github.GITHUB_LINKS_MIGRATION] = True
    await item_links_write.on_wave([stored(_copy(PULL, **{github.COMMITS_KEY: [MERGE]}))])
    src = KnowledgeSource(ORG, NS, "repos", "github", "id-repos")
    copies = [{"source_uri": PULL, "revision": "2"}]  # past its record's revision
    # no derive runs while the fleet cannot be read, so no copy is marked for one
    gate[github.GITHUB_LINKS_MIGRATION] = None
    await item_links_write.behind(src, copies)
    assert "links_behind" not in copies[0]
    gate[github.GITHUB_LINKS_MIGRATION] = True
    await item_links_write.behind(src, copies)
    assert copies[0].get("links_behind") == "1"
