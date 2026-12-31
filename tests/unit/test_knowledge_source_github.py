"""A `github` source through the source ops: its repository items, the gate, the probe of
the App's installation, the attestation private repositories need, and what list answers,
over the in-memory registry of the source ops' tests and the GitHub API of
`tests.unit.github_issues_fake`. Every repository is made up here."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import httpx
import pydantic
import pytest

from server.clients import github_issues
from server.core.errors import BadConfigError, LoomServerError, OverloadedError
from server.knowledge.api import ops_sources
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceCheckInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import source_probes, source_sync_github
from server.knowledge.app import sources as app
from server.knowledge.domain import sources as domain
from server.knowledge.domain.kinds import github
from server.knowledge.domain.source_controls import GITHUB_RETENTION_MIGRATION
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import arg_check, mcp_op
from tests.unit.github_issues_fake import (
    INSTALLATION,
    MARKED_LEVELS,
    FakeGitHub,
    at,
    credential,
    pem,
)
from tests.unit.test_knowledge_source_slack import _World
from tests.unit.test_knowledge_source_slack import world as world  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

API, WEB, SECRET = "acme/api", "acme/web", "acme/secret"
ATTESTED = {"private_repositories_attested": True}


@pytest.fixture(scope="module")
def key() -> tuple[str, Any]:
    return pem()


@pytest.fixture
def hub(world: _World, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """Two public repositories and a private one, all in the installation; every build
    runs the migration before the github gate's."""
    api = FakeGitHub(key[1]).install(monkeypatch)
    api.repo(API)
    api.repo(WEB)
    api.repo(SECRET, private=True)
    api.issue(API, 1, updated=10, title="Login fails")
    world.fleet["runs"] = domain.GITHUB_SOURCE_MIGRATION - 1
    return api


def _repo(full_name: str, **kw: Any) -> dict[str, Any]:
    owner, name = full_name.split("/")
    return {"type": "repository", "owner": owner, "name": name, **kw}


def _add(key: tuple[str, Any], *names: str, **kw: Any) -> KnowledgeSourceAddInput:
    body: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "issues",
        "kind": "github",
        "items": [_repo(n) for n in names or (API,)],
        "credential": credential(key[0]),
    }
    return KnowledgeSourceAddInput(**(body | kw))


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="issues", **kw)


def _refusal(call: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value.to_detail()


def _stored(world: _World) -> Any:
    return world.store.rows[(ORG, NS, "issues")]


def test_an_add_waits_for_every_build_that_knows_the_kind(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    world.fleet["ready"] = False
    with pytest.raises(OverloadedError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(key)))
    assert e.value.to_detail()["reason"] == "rollout_incomplete"
    assert domain.GITHUB_SOURCE_MIGRATION in world.fleet["asked"]
    assert world.store.rows == {}


def test_an_add_with_retention_waits_for_every_build_that_applies_it(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    """Fails when an add writes retention on a `github` source while a replica that reads
    the controls row as unreadable still runs: that replica would block the source's turns."""
    retention = {"retention_days": 365, "retention_scope": "all"}
    world.fleet.update(ready=False, runs=GITHUB_RETENTION_MIGRATION - 1)
    with pytest.raises(OverloadedError) as e:
        asyncio.run(app.handle_knowledge_source_add(_add(key, retention=retention)))
    assert e.value.to_detail()["reason"] == "rollout_incomplete"
    assert world.fleet["asked"][-1] == GITHUB_RETENTION_MIGRATION
    assert world.store.rows == {} and world.controls == {}
    # A dry run stores nothing, so no build has to read it.
    world.fleet["asked"].clear()
    asyncio.run(app.handle_knowledge_source_add(_add(key, retention=retention, dry_run=True)))
    assert GITHUB_RETENTION_MIGRATION not in world.fleet["asked"]
    assert world.store.rows == {} and world.controls == {}
    world.fleet["runs"] = GITHUB_RETENTION_MIGRATION
    asyncio.run(app.handle_knowledge_source_add(_add(key, retention=retention)))
    row = world.controls["issues"]
    assert (row["retention_days"], row["retention_scope"]) == (365, "all")
    assert (ORG, NS, "issues") in world.store.rows


def test_an_add_stores_each_repository_and_answers_what_the_probe_found(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    items = [_repo("Acme/API", ignore_labels=[" Wontfix", "wontfix"]), _repo(WEB)]
    out = asyncio.run(app.handle_knowledge_source_add(_add(key, items=items)))
    assert [r.model_dump() for r in out.probe.repositories] == [
        {"repository": API, "id": 1000, "private": False, "installed": True},
        {"repository": WEB, "id": 1001, "private": False, "installed": True},
    ]
    assert out.probe.sample == ["#1 Login fails"] and out.probe.checked == 2
    src = _stored(world)
    assert src.items == [
        {
            "type": "repository",
            "id": API,
            "owner": "Acme",
            "name": "API",
            "ignore_labels": ["wontfix"],
        },
        {"type": "repository", "id": WEB, "owner": "acme", "name": "web"},
    ]
    assert src.config == {} and "private_repositories_attested" not in src.kind_options
    # Author tags default to on for an issue thread, the option itself unset.
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    entry = listed.sources[0]
    assert entry.kind_options is not None and entry.kind_options.author_tags is None
    assert entry.author_tag_types == ["issue_thread"]


def test_a_public_repository_outside_the_installation_is_read(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    hub.repo("other/lib", installed=False)
    out = asyncio.run(app.handle_knowledge_source_add(_add(key, API, "other/lib")))
    assert [(r.repository, r.installed) for r in out.probe.repositories] == [
        (API, True),
        ("other/lib", False),
    ]


def test_a_private_repository_needs_a_person_s_attestation(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    refused = _refusal(app.handle_knowledge_source_add(_add(key, API, SECRET)))
    assert (refused["code"], refused["reason"]) == ("BAD_CONFIG", "private_not_attested")
    assert refused["repositories"] == [SECRET] and SECRET in refused["message"]
    assert world.store.rows == {}
    # A dry run answers which repositories are private, so the person can be asked.
    dry = asyncio.run(app.handle_knowledge_source_add(_add(key, API, SECRET, dry_run=True)))
    assert [(r.repository, r.private) for r in dry.probe.repositories] == [
        (API, False),
        (SECRET, True),
    ]
    # Sent outside `kind_options`, it is no attestation.
    refused = _refusal(
        app.handle_knowledge_source_add(_add(key, API, SECRET, private_repositories_attested=True))
    )
    assert refused["reason"] == "private_not_attested"


def test_an_attestation_outside_kind_options_is_named_ignored_and_stores_nothing(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    sent = _add(key, private_repositories_attested=True)
    args = sent.model_dump(exclude_unset=True) | {"private_repositories_attested": True}
    op = OPERATIONS_BY_NAME["knowledge.source.add"]
    assert arg_check.named_argument_error(op, args) is None
    assert arg_check.ignored_block(op, args) == {"ignored_args": ["private_repositories_attested"]}
    asyncio.run(app.handle_knowledge_source_add(sent))
    assert "private_repositories_attested" not in _stored(world).kind_options


def test_an_attestation_stores_when_and_what_it_covers(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    sent = _add(key, API, SECRET, kind_options=ATTESTED)
    out = asyncio.run(app.handle_knowledge_source_add(sent))
    stored = _stored(world).kind_options["private_repositories_attested"]
    covered = github.attested_sha256([(1002, SECRET)])
    assert set(stored) == {"at", "sha256", "repository_ids"} and stored["sha256"] == covered
    assert stored["repository_ids"] == [1002]
    subject = app.source_add_audit_subject(sent, out.model_dump())
    assert subject["private_repositories_attestation"] == {"sha256": covered}
    assert "acme" not in str(subject["private_repositories_attestation"])
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="issues")
        )
    )
    for entry in (listed.sources[0], inspected):
        assert entry.kind_options is not None
        assert entry.kind_options.private_repositories_attested is True


def test_an_update_that_adds_a_private_repository_needs_the_attestation(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key)))
    refused = _refusal(app.handle_knowledge_source_update(_update(add_items=[_repo(SECRET)])))
    assert (refused["reason"], refused["repositories"]) == ("private_not_attested", [SECRET])
    assert [i["id"] for i in _stored(world).items] == [API]
    # A public repository needs none.
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=[_repo(WEB)])))
    assert [i["id"] for i in _stored(world).items] == [API, WEB]
    asyncio.run(
        app.handle_knowledge_source_update(
            _update(add_items=[_repo(SECRET)], kind_options=ATTESTED)
        )
    )
    src = _stored(world)
    assert [i["id"] for i in src.items] == [API, WEB, SECRET]
    stored = src.kind_options["private_repositories_attested"]
    assert stored["sha256"] == github.attested_sha256([(1002, SECRET)])
    # A stored attestation covers the repositories it was given for, never a later one.
    hub.repo("acme/vault", private=True)
    refused = _refusal(app.handle_knowledge_source_update(_update(add_items=[_repo("acme/vault")])))
    assert (refused["reason"], refused["repositories"]) == ("private_not_attested", ["acme/vault"])
    assert [i["id"] for i in _stored(world).items] == [API, WEB, SECRET]
    sent = _update(add_items=[_repo("acme/vault")], kind_options=ATTESTED)
    hub.requests.clear()
    out = asyncio.run(app.handle_knowledge_source_update(sent))
    # One probe, of every repository: the added one is not probed on its own first.
    assert hub.paths().count("/installation/repositories") == 1
    covered = github.attested_sha256([(1002, SECRET), (1003, "acme/vault")])
    stored = _stored(world).kind_options["private_repositories_attested"]
    assert (stored["sha256"], stored["repository_ids"]) == (covered, [1002, 1003])
    # The answer's probe is of every repository the attestation was given over, and the
    # audit row names it by the hash the source stores.
    assert [r.repository for r in out.probe.repositories] == [API, WEB, SECRET, "acme/vault"]
    subject = app.source_update_audit_subject(sent, out.model_dump())
    assert subject["private_repositories_attestation"] == {"sha256": covered}
    assert "acme" not in str(subject["private_repositories_attestation"])


def _acknowledging(monkeypatch: pytest.MonkeyPatch, *, person: bool) -> None:
    """A collection of three readers, every live process keeping acknowledgements, and a
    caller who is a person over HTTP (`person`) or a bot."""
    from server.identity.app.collection_readers import Readers
    from server.knowledge.app import collection_wide_ack as cwa

    async def readers(org: str, namespace: str) -> Readers:
        return Readers(frozenset({"ada@example.com", "bo@example.com", "cy@example.com"}))

    async def kept() -> bool:
        return True

    monkeypatch.setattr(cwa.collection_readers, "readers", readers)
    monkeypatch.setattr(cwa, "keeping", kept)
    monkeypatch.setattr(cwa.document_rules, "person_over_http", lambda **_: person)


def test_an_add_dry_run_answers_its_rule_as_the_attested_add_stores_it(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an add's dry run whose probe found a private repository, which the add
    must attest and then needs the acknowledgement for, answers a rule that needs none
    beside offers and a hash that need one; or when one of public repositories alone
    answers that it needs one."""
    _acknowledging(monkeypatch, person=True)
    dry = asyncio.run(app.handle_knowledge_source_add(_add(key, API, SECRET, dry_run=True)))
    assert dry.ack_hash and dry.reader_count == 3
    assert dry.access_rule is not None and dry.access_rule.acknowledgement == "ack_due"
    assert [p.needs_ack for p in dry.paths or [] if p.access == "namespace"] in ([], [True])
    public = asyncio.run(app.handle_knowledge_source_add(_add(key, API, WEB, dry_run=True)))
    assert not public.ack_hash
    assert public.access_rule is not None and public.access_rule.acknowledgement is None
    assert world.store.rows == {}


def test_an_update_attesting_private_repositories_takes_its_acknowledgement_in_its_call(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the update op, attesting the private repositories of a source that read
    public ones alone, which every reader of its collection then reads, lands without the
    acknowledgement: a person's call without its hash is refused 422
    acknowledgement_required with nothing stored; its dry run answers the hash, stores
    nothing and audits as a dry run; its confirm with that hash stores the attestation
    and the acknowledgement; a bot's call is stored withheld at once, named in
    `applied`."""
    from server.knowledge.app import collection_wide_ack as cwa

    asyncio.run(app.handle_knowledge_source_add(_add(key)))
    held = _stored(world)
    assert cwa.state(held) is None
    attest: dict[str, Any] = {"add_items": [_repo(SECRET)], "kind_options": ATTESTED}
    _acknowledging(monkeypatch, person=True)
    refused = _refusal(app.handle_knowledge_source_update(_update(**attest)))
    assert refused["reason"] == "acknowledgement_required"
    assert _stored(world) == held
    dry = _update(**attest, dry_run=True)
    preview = asyncio.run(app.handle_knowledge_source_update(dry))
    assert preview.reader_count == 3 and preview.ack_hash
    assert preview.exposure is not None
    assert [r.id for r in preview.exposure.roots] == [API, SECRET]
    assert _stored(world) == held
    audited = app.source_update_audit_subject(dry, preview.model_dump())
    assert audited["dry_run"] is True and "private_repositories_attestation" in audited
    # Only the attestation's dry run reaches that row: a stored update's names none.
    plain = app.source_update_audit_subject(_update(**attest), preview.model_dump())
    assert "dry_run" not in plain
    confirm = _update(**attest, collection_wide_ack=preview.ack_hash)
    out = asyncio.run(app.handle_knowledge_source_update(confirm))
    src = _stored(world)
    assert [i["id"] for i in src.items] == [API, SECRET] and not out.applied
    assert src.kind_options["private_repositories_attested"]["repository_ids"] == [1002]
    assert cwa.state(src) == "ok" and src.collection_wide_ack["reader_count"] == 3
    assert src.collection_wide_ack["preview_sha256"] == preview.ack_hash
    # A bot's attestation, of a source that again reads public repositories alone.
    world.store.rows[(ORG, NS, "issues")] = held
    _acknowledging(monkeypatch, person=False)
    out = asyncio.run(app.handle_knowledge_source_update(_update(**attest)))
    src = _stored(world)
    assert [i["id"] for i in src.items] == [API, SECRET] and not src.collection_wide_ack
    assert cwa.withheld(src)
    assert [(a.field, a.reason) for a in out.applied] == [
        ("collection_wide_ack", "acknowledgement_due")
    ]


def test_an_update_of_a_covered_private_repository_needs_no_new_attestation(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key, API, SECRET, kind_options=ATTESTED)))
    stored = _stored(world).kind_options
    changed = _repo(SECRET, ignore_labels=["wontfix"])
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=[changed])))
    src = _stored(world)
    assert src.items[1]["ignore_labels"] == ["wontfix"] and src.kind_options == stored
    # A repository made private after the attestation is not one it covers.
    hub.repos[API].private = True
    refused = _refusal(
        app.handle_knowledge_source_update(
            _update(add_items=[_repo(API, ignore_labels=["wontfix"])])
        )
    )
    assert (refused["reason"], refused["repositories"]) == ("private_not_attested", [API])


def test_an_attestation_retries_when_another_update_adds_a_repository_during_its_probe(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key, API, SECRET, kind_options=ATTESTED)))
    hub.repo("acme/vault", private=True)
    covered = [(1002, SECRET), (1003, "acme/vault")]
    added = {"private_repositories_attested": github.attestation({"at": at(0)}, covered)}
    probe = source_probes.probe

    async def _probe_while_added(*args: Any, **kw: Any) -> source_probes.Probe:
        found = await probe(*args, **kw)
        # Another update adds an attested private repository meanwhile.
        row = _stored(world)
        vault = {"type": "repository", "id": "acme/vault", "owner": "acme", "name": "vault"}
        world.store.rows[(ORG, NS, "issues")] = dataclasses.replace(
            row, items=[*row.items, vault], kind_options=row.kind_options | added
        )
        return found

    monkeypatch.setattr(source_probes, "probe", _probe_while_added)
    # An attestation alone probed the two repositories the source held: stored, it would
    # leave the added one out.
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_update(_update(kind_options=ATTESTED)))
    stored = _stored(world).kind_options["private_repositories_attested"]
    assert stored["repository_ids"] == [1002, 1003]


def test_an_update_that_changes_items_asks_for_a_plain_sync(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key)))
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=[_repo(WEB)])))
    # The turn lists the added repository from its first issue: no full listing of all.
    detail = json.loads(world.store.states["issues"]["detail"])
    assert detail["requested_at"] and detail["full"] is False


def test_a_repository_a_cut_installation_list_misses_is_looked_up(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    hub.queue("/installation/repositories", httpx.Response(502))
    out = asyncio.run(
        app.handle_knowledge_source_add(_add(key, API, SECRET, kind_options=ATTESTED))
    )
    # A private repository the token reads is the installation's.
    assert [(r.repository, r.private, r.installed) for r in out.probe.repositories] == [
        (API, False, False),
        (SECRET, True, True),
    ]
    assert [i["id"] for i in _stored(world).items] == [API, SECRET]


@pytest.mark.parametrize(
    ("item", "said"),
    [
        (_repo("-acme/api"), "owner and name of a GitHub repository"),
        ({"type": "repository", "id": "acme"}, "owner and name of a GitHub repository"),
        ({"type": "repository", "owner": "acme"}, "owner and name of a GitHub repository"),
        (_repo(API, id="acme/web"), "is not acme/api"),
        (_repo(API, ignore_labels=[f"l{n}" for n in range(51)]), "at most 50 entries"),
        (_repo(API, ignore_issue_authors=["a" * 257]), "1 to 256 characters"),
        (_repo(API, ignore_comment_authors=[" "]), "1 to 256 characters"),
        (_repo(API, ignore_labels=["bug", 7]), "each entry a string of 1 to 256"),
        (_repo(API, ignore_labels="bug"), "at most 50 entries"),
        (_repo(API, description="the API"), "description"),
        (_repo(API, pulls="yes"), "pulls: true or false"),
    ],
)
def test_a_repository_item_that_is_not_one_is_refused_before_any_request(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], item: dict[str, Any], said: str
) -> None:
    with pytest.raises(BadConfigError, match=said):
        asyncio.run(app.handle_knowledge_source_add(_add(key, items=[item])))
    assert hub.requests == [] and world.store.rows == {}


def test_a_repository_s_id_is_its_owner_and_name_without_case(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    items = [{"type": "repository", "id": "ACME/API", "owner": "ACME", "name": "API"}]
    items.append({"type": "repository", "id": "Acme/Web"})
    asyncio.run(app.handle_knowledge_source_add(_add(key, items=items)))
    assert _stored(world).items == [
        {"type": "repository", "id": API, "owner": "ACME", "name": "API"},
        {"type": "repository", "id": WEB, "owner": "Acme", "name": "Web"},
    ]


def test_more_than_the_most_items_is_refused() -> None:
    items = [_repo(f"acme/r{n}") for n in range(domain.MAX_ITEMS + 1)]
    with pytest.raises(pydantic.ValidationError):
        KnowledgeSourceAddInput(org=ORG, namespace=NS, name="issues", kind="github", items=items)


def test_an_installation_that_could_write_is_refused_naming_each_permission(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    hub.permissions |= {"issues": "write", "contents": "write"}
    refused = _refusal(app.handle_knowledge_source_add(_add(key)))
    assert (refused["code"], refused["reason"]) == ("CREDENTIAL_REFUSED", "permission_refused")
    assert refused["permissions"] == ["contents:write", "issues:write"]
    assert "read-only access to issues and metadata" in refused["message"]
    assert world.store.rows == {}


@pytest.mark.parametrize("level", list(MARKED_LEVELS.values()), ids=list(MARKED_LEVELS))
def test_a_probe_s_refusal_holds_nothing_of_a_level_of_another_shape(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], draw_scope: Any, level: Any
) -> None:
    """Fails when the probe's refusal, its message or its `detail`, holds any of a level
    the installation's answer states in another shape."""
    hub.permissions |= {"contents": level}
    with pytest.raises(source_probes.CredentialRefused) as refused:
        asyncio.run(source_probes.probe("github", {}, credential(key[0]), items=[_repo(API)]))
    named = ["contents:unrecognised_level"]
    detail = dict(refused.value.detail)
    checks = detail.pop("checks")
    assert detail == {"reason": "permission_refused", "permissions": named}
    assert [c["name"] for c in checks] == ["credential", "permissions"]
    assert str(refused.value).endswith("and nothing more: contents:unrecognised_level")
    assert "marker" not in str(refused.value) and "marker" not in json.dumps(checks)


def test_an_add_and_a_check_name_a_level_of_another_shape_by_its_fixed_word(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key)))
    hub.permissions |= {"contents": "Write <b>marker</b>"}
    checked = asyncio.run(
        app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="issues")
        )
    )
    assert not checked.reachable
    assert checked.summary.endswith("and nothing more: contents:unrecognised_level")
    refused = _refusal(app.handle_knowledge_source_add(_add(key, name="issues-again")))
    assert (refused["code"], refused["reason"]) == ("CREDENTIAL_REFUSED", "permission_refused")
    assert refused["permissions"] == ["contents:unrecognised_level"]
    assert "marker" not in checked.summary and "marker" not in json.dumps(refused)


@pytest.mark.parametrize(
    "change",
    [
        {"add_items": [_repo(WEB)]},
        {"add_items": [_repo(API, ignore_labels=["wontfix"])]},
        {"kind_options": ATTESTED},
    ],
    ids=["adds_a_repository", "changes_a_held_one", "attests"],
)
def test_an_update_that_probes_names_a_level_of_another_shape_by_its_fixed_word(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], change: dict[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key)))
    stored = _stored(world)
    hub.permissions |= {"contents": "Write <b>marker</b>"}
    refused = _refusal(app.handle_knowledge_source_update(_update(**change)))
    assert (refused["code"], refused["reason"]) == ("CREDENTIAL_REFUSED", "permission_refused")
    assert refused["permissions"] == ["contents:unrecognised_level"]
    assert "marker" not in json.dumps(refused)
    assert _stored(world) == stored


def test_an_installation_github_does_not_know_is_a_refused_credential(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    gone = credential(key[0], installation=INSTALLATION + 1)
    refused = _refusal(app.handle_knowledge_source_add(_add(key, credential=gone)))
    assert (refused["code"], refused["reason"]) == ("CREDENTIAL_REFUSED", "refused")
    assert world.store.rows == {}


def test_a_credential_that_is_not_an_app_s_is_refused_before_any_request(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    refused = _refusal(app.handle_knowledge_source_add(_add(key, credential="ghp_not-an-app")))
    assert (refused["code"], refused["reason"]) == ("CREDENTIAL_REFUSED", "credential_form")
    assert "ghp_not-an-app" not in str(refused)
    assert hub.requests == [] and world.store.rows == {}


def test_a_credential_s_refusal_is_the_form_s_text_and_none_of_the_parser_s_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the probe's refusal keeps the text of the error the parser raised."""

    def unparsed(_credential: str) -> Any:
        raise ValueError("no app credential: ghp_not-an-app")

    monkeypatch.setattr(source_sync_github, "application", unparsed)
    with pytest.raises(source_probes.CredentialRefused) as refused:
        asyncio.run(source_probes.probe("github", {}, "ghp_not-an-app", items=[]))
    assert str(refused.value) == github.CREDENTIAL_FORM
    line = "The credential is not a GitHub App's id, installation id and private key"
    assert refused.value.detail == {
        "reason": "credential_form",
        "checks": [{"name": "credential", "outcome": "refused", "detail": line}],
    }


def test_a_repository_the_installation_cannot_read_is_named(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    hub.repo("other/hidden", private=True, installed=False)
    refused = _refusal(app.handle_knowledge_source_add(_add(key, API, "other/hidden", "x/y")))
    assert (refused["code"], refused["reason"]) == ("SOURCE_UNREACHABLE", "repository_unreadable")
    assert refused["repositories"] == ["other/hidden", "x/y"]
    assert world.store.rows == {}


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(301, headers={"location": "https://api.github.com/repositories/9"}),
        httpx.Response(403, json={"message": "Resource not accessible by integration"}),
    ],
)
def test_a_repository_github_refuses_or_names_moved_is_named_with_the_others(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], answer: httpx.Response
) -> None:
    hub.queue("/repos/acme/old", answer)
    refused = _refusal(app.handle_knowledge_source_add(_add(key, "acme/old", API, "x/y")))
    assert (refused["code"], refused["reason"]) == ("SOURCE_UNREACHABLE", "repository_unreadable")
    assert refused["repositories"] == ["acme/old", "x/y"]


def test_a_lookup_github_does_not_answer_refuses_as_unreachable(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    hub.queue("/repos/acme/new", httpx.Response(503))
    refused = _refusal(app.handle_knowledge_source_add(_add(key, "acme/new")))
    assert refused["code"] == "SOURCE_UNREACHABLE" and "reason" not in refused
    assert "http_503" in refused["message"] and world.store.rows == {}


def test_a_probe_of_a_large_installation_answers_within_its_bound(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], budget_waits: list[float]
) -> None:
    # 3,000 repositories come before the source's in the installation's list, and as many
    # of the source's are outside it: read whole, or looked up one after another, at the
    # documented rate they would take longer than the probe's bound.
    for n in range(3000):
        hub.repo(f"acme/repo-{n:04}")
    inside = [f"zeta/svc-{n:02}" for n in range(20)]
    outside = [f"other/lib-{n:02}" for n in range(20)]
    for name in inside:
        hub.repo(name)
    for name in outside:
        hub.repo(name, installed=False)
    out = asyncio.run(app.handle_knowledge_source_add(_add(key, *inside, *outside, dry_run=True)))
    # The pages read do not name them: each is looked up, and is no private one.
    assert [(r.repository, r.installed) for r in out.probe.repositories] == [
        (name, False) for name in (*inside, *outside)
    ]
    assert hub.paths().count("/installation/repositories") == 3
    assert hub.paths().count("/repos/zeta/svc-00") == 1
    assert sum(budget_waits) < float(settings.knowledge_source_probe_timeout_s)


def test_a_probe_asks_only_the_titles_it_shows(
    world: _World, hub: FakeGitHub, key: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A page of 100 issues this long passes the client's byte bound; the five newest do not.
    for n in range(2, 31):
        hub.issue(API, n, updated=10 + n, body="x" * 2048)
    monkeypatch.setattr(github_issues, "PAGE_MAX_BYTES", 20 * 1024)
    out = asyncio.run(app.handle_knowledge_source_add(_add(key, dry_run=True)))
    assert out.probe.sample == [f"#{n} Issue {n}" for n in range(30, 25, -1)]
    assert (out.probe.documents, out.probe.more) == (5, True)
    [listing] = [r for r in hub.requests if r.url.path == f"/repos/{API}/issues"]
    assert listing.url.params["per_page"] == str(source_probes.SAMPLE_TITLES)


def test_check_answers_each_repository(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add(key, API, WEB)))
    out = asyncio.run(
        app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="issues")
        )
    )
    assert out.reachable and [r.repository for r in out.repositories] == [API, WEB]


def test_a_probe_samples_no_private_repository_an_attestation_does_not_cover(
    world: _World, hub: FakeGitHub, key: tuple[str, Any]
) -> None:
    hub.issue(SECRET, 2, updated=20, title="Rotate the signing key")
    hub.issue(WEB, 3, updated=15, title="Dark mode")
    # Without the attestation the sample is the first public repository's, as a turn reads.
    dry = asyncio.run(app.handle_knowledge_source_add(_add(key, SECRET, WEB, dry_run=True)))
    assert (dry.probe.sample, dry.probe.documents) == (["#3 Dark mode"], 1)
    alone = asyncio.run(app.handle_knowledge_source_add(_add(key, SECRET, dry_run=True)))
    assert (alone.probe.sample, alone.probe.documents, alone.probe.more) == ([], 0, False)
    # Attested in the call, a private repository is read.
    out = asyncio.run(
        app.handle_knowledge_source_add(_add(key, SECRET, WEB, kind_options=ATTESTED))
    )
    assert out.probe.sample == ["#2 Rotate the signing key"]
    # A repository made private after the attestation is not one it covers: check shows
    # none of its titles.
    hub.repos[SECRET].repo_id = 2000  # made again, private
    checked = asyncio.run(
        app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="issues")
        )
    )
    assert checked.reachable and checked.sample == ["#3 Dark mode"]


def test_mcp_refuses_the_attestation_and_names_the_cli() -> None:
    # MCP refuses an add whatever it carries, since it takes a credential; an update names
    # the attestation as a person's.
    update = ops_sources.knowledge_source_update
    assert ops_sources.knowledge_source_add.person_fields is None
    assert update.person_fields is not None
    assert update.person_fields(_update(kind_options=ATTESTED)) == (
        "private_repositories_attested",
    )
    assert update.person_fields(_update()) == ()
    instead = mcp_op._PERSON_FIELD_INSTEAD["private_repositories_attested"]
    assert "`loom knowledge source add` (or `update`)" in instead
    assert "--namespace <ns> --name <source> --private-repositories-attested" in instead
    # The dashboard has no form for the option yet.
    assert "dashboard" not in instead
