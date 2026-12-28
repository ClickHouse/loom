# ruff: noqa: F811 — the fixtures are imported from test_namespace_ontology and named in signatures
"""namespace.set_inherited_ontology and namespace.ontology_verbs over the fake
`loom.namespace_ontology` of test_namespace_ontology: each action's row and answer, its
dry run, its refusals, the consequence with the stored facts it counts, the audit subject,
and the verbs the namespace's facts store that its vocabulary holds in no form."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import PreconditionFailedError, ValidationError
from server.identity.api.models_ontology_inherited import NamespaceOntologyVerbsInput
from server.identity.app import namespace_ontology as onto
from server.identity.app import ontology_inherited, ontology_lease, ontology_refs
from server.identity.domain.ontology_layers import ORG_LAYER, SEED_BY_NAME
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.identity.domain.relation_map import stored_form
from server.observability import degradations
from server.settings import settings
from tests.unit._ontology_rows import stored_row
from tests.unit.claims_fake import memory_claims
from tests.unit.ontology_refs_fake import Leases
from tests.unit.ontology_refs_fake import row as ref_row
from tests.unit.test_namespace_ontology import (  # noqa: F401 — fixtures
    READ,
    T0,
    Ontology,
    RefRows,
    Refs,
    _entity,
    _inherited,
    _list,
    _register,
    admin,
    clock,
    fleet,
    ref_rows,
    refs,
    table,
)

# The stored form of `caused_by`'s inverse.
CAUSES = stored_form("causes")
# The refs writer itself: the autouse `ref_rows` fixture records its calls in its place.
WRITE_ENTRY_ROWS = ontology_refs.write_entry_rows
# A code ref of `blocks`, as sent and as stored.
BLOCKER = "billing/blockers.py#Blocker"
BLOCKER_REF = f"{READ}:{BLOCKER}"


@pytest.fixture(autouse=True)
def scope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ontology_inherited, "request_scope", lambda: WHOLE_NAMESPACE)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The stored facts per form the consequence counts, and each read's arguments."""
    reads: list[dict[str, Any]] = []

    async def counts(org: str, ns: str, **kw: Any) -> dict[str, int]:
        reads.append({"org": org, "ns": ns, **kw})
        return {CAUSES: 8}

    monkeypatch.setattr(ontology_inherited.namespace_tune, "relation_form_counts", counts)
    return reads


async def test_a_hide_stores_the_seed_relations_row_and_answers_before_and_after(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    out = await _inherited("hide", name="blocks")
    assert (out.written, out.dry_run, out.folds) == (True, False, [])
    assert out.consequence == "blocks stops applying in eng: links refuse it, and no fact reads it."
    assert (out.previous.sha256, out.previous.hidden) == ("absent", False)
    assert (out.entry.origin, out.entry.status, out.entry.hidden) == ("seed", "tombstoned", True)
    [row] = table.final()
    assert (row["status"], row["inverse"], row["aliases"], row["created_by"]) == (
        "tombstoned_follows",
        "",
        [],
        "admin@example.com",
    )
    assert fleet == [398]
    # Hidden already: nothing is stored.
    again = await _inherited("hide", name="blocks")
    assert not again.written and len(table.ch.inserted("namespace_ontology")) == 1
    assert again.consequence == "Nothing to change: blocks already has that state in eng."
    clock[0] = clock[0].replace(minute=1)
    shown = await _inherited("show", name="blocks")
    assert shown.consequence == "blocks applies in eng again, as it was before it was hidden."
    assert table.final()[0]["status"] == "follows"


async def test_an_action_on_a_seed_relation_with_no_row_keeps_the_seeds_description(
    table: Ontology, fleet: list[int], clock: list[datetime], counted: list[dict[str, Any]]
) -> None:
    seed = SEED_BY_NAME["caused_by"].description
    used = await _inherited("use_for_memory_facts", name="caused_by")
    # the row stores no text of its own: the seed's is served, as before the action
    assert (table.final()[0]["description"], used.previous.description) == ("", seed)
    assert used.entry.description == seed
    clock[0] = clock[0].replace(minute=1)
    undone = await _inherited("inherit_memory_facts", name="caused_by")
    [listed] = await _list(names=["caused_by"], status=None)
    assert (undone.entry.description, listed.description) == (seed, seed)
    # a description the namespace sets is its own
    clock[0] = clock[0].replace(minute=2)
    await _register(name="caused_by", description="Root cause.")
    [listed] = await _list(names=["caused_by"], status=None)
    assert listed.description == "Root cause."


async def test_a_dry_run_answers_as_the_change_and_stores_nothing(
    table: Ontology,
    fleet: list[int],
    counted: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @asynccontextmanager
    async def no_lease(*_: Any) -> Any:
        raise AssertionError("a dry run takes no lease")
        yield

    monkeypatch.setattr(ontology_lease, "scope_lease", no_lease)
    out = await _inherited("use_for_memory_facts", name="caused_by", dry_run=True)
    assert (out.written, out.dry_run, out.folds) == (False, True, ["causes"])
    assert out.consequence == (
        "caused_by is used for memory facts in eng; 8 stored facts written as causes read as "
        "caused_by, the other way."
    )
    assert out.entry.memory_facts and not out.previous.memory_facts
    assert table.ch.inserted("namespace_ontology") == []
    assert counted == [{"org": "acme", "ns": "eng", "scope": WHOLE_NAMESPACE, "forms": [CAUSES]}]
    # It refuses as the change would.
    with pytest.raises(ValidationError) as refused:
        await _inherited("show", name="caused_by", dry_run=True)
    assert refused.value.extra["reason"] == "not_hidden"


async def test_memory_facts_actions_pin_and_inherit_unpins(
    table: Ontology, fleet: list[int], clock: list[datetime], counted: list[dict[str, Any]]
) -> None:
    used = await _inherited("use_for_memory_facts", name="caused_by")
    assert table.final()[0]["status"] == "accepted"
    assert (used.entry.memory_facts, used.entry.memory_facts_own) == (True, True)
    assert (used.previous.memory_facts, used.previous.memory_facts_own) == (False, False)
    snap = await onto.load_snapshot("acme", "eng")
    assert snap.relation_map.by_stored[CAUSES] == ("caused_by", True)
    clock[0] = clock[0].replace(minute=1)
    stopped = await _inherited("stop_using_for_memory_facts", name="caused_by")
    assert stopped.consequence == (
        "caused_by is no longer used for memory facts in eng; facts keep their verb, so 8 "
        "stored facts written as causes no longer read as caused_by."
    )
    assert table.final()[0]["status"] == "unused"
    assert (stopped.entry.memory_facts, stopped.entry.memory_facts_own) == (False, True)
    clock[0] = clock[0].replace(minute=2)
    assert (used.folds, stopped.folds) == (["causes"], ["causes"])
    inherited = await _inherited("inherit_memory_facts", name="caused_by")
    assert inherited.consequence == (
        "eng takes caused_by's memory-facts use from the seed again; it stays not used here."
    )
    assert table.final()[0]["status"] == "follows"
    assert inherited.entry.memory_facts_own is False
    # Stop on a relation no row stores is a choice of its own: not used, now set here.
    stays = await _inherited("stop_using_for_memory_facts", name="blocks")
    assert stays.consequence == (
        "blocks stays not used for memory facts in eng, now chosen here; inherit_memory_facts "
        "gives the choice back to the seed."
    )
    # The use stays, so no spelling starts or stops reading as the relation.
    assert (inherited.folds, stays.folds) == ([], [])
    again = await _inherited("stop_using_for_memory_facts", name="blocks", dry_run=True)
    assert (again.written, again.folds) == (False, [])


async def test_inherit_memory_facts_takes_the_use_the_org_layer_chooses(
    table: Ontology, fleet: list[int], clock: list[datetime], counted: list[dict[str, Any]]
) -> None:
    """Fails when a consequence says a seed relation's memory-facts use comes from the seed,
    or stays not used, where the org layer's row of it chooses the use: the org uses
    caused_by, so eng's pinned use stays."""
    org_row = {
        **stored_row("relation_verb", "caused_by"),
        "org": "acme",
        "namespace": ORG_LAYER,
        "created_at": T0,
        "updated_at": T0,
        "created_by": "",
        "source": "",
    }
    await table.ch.insert("loom.namespace_ontology", [org_row])
    await _inherited("use_for_memory_facts", name="caused_by")
    clock[0] = clock[0].replace(minute=1)
    inherited = await _inherited("inherit_memory_facts", name="caused_by")
    assert inherited.consequence == (
        "eng takes caused_by's memory-facts use from org acme again; it stays used here."
    )
    assert (inherited.entry.memory_facts, inherited.entry.memory_facts_own) == (True, False)
    clock[0] = clock[0].replace(minute=2)
    pinned = await _inherited("use_for_memory_facts", name="caused_by")
    assert pinned.consequence == (
        "caused_by stays used for memory facts in eng, now chosen here; inherit_memory_facts "
        "gives the choice back to org acme."
    )


async def test_a_failed_count_drops_the_count_and_never_the_change(
    table: Ontology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fails(*_: Any, **__: Any) -> dict[str, int]:
        raise TimeoutError("slow")

    monkeypatch.setattr(ontology_inherited.namespace_tune, "relation_form_counts", fails)
    with degradations.scoped():
        out = await _inherited("use_for_memory_facts", name="caused_by")
        notes = degradations.current()
    assert out.written
    assert out.consequence == (
        "caused_by is used for memory facts in eng; facts written as causes read as caused_by, "
        "the other way."
    )
    assert notes == ["identity: relation_counts_unread (TimeoutError)"]


async def test_a_memory_facts_action_on_a_hidden_relation_takes_effect_once_shown(
    table: Ontology, fleet: list[int], clock: list[datetime], counted: list[dict[str, Any]]
) -> None:
    await _inherited("hide", name="caused_by")
    clock[0] = clock[0].replace(minute=1)
    out = await _inherited("use_for_memory_facts", name="caused_by")
    assert out.consequence == (
        "caused_by is hidden in eng; once shown, it is used for memory facts there."
    )
    assert out.folds == []  # hidden, memory facts read none of its spellings yet
    assert table.final()[0]["status"] == "tombstoned"
    assert (out.entry.hidden, out.entry.memory_facts) == (True, True)
    # Hidden, it claims no stored form.
    snap = await onto.load_snapshot("acme", "eng")
    assert CAUSES not in snap.relation_map.by_stored
    clock[0] = clock[0].replace(minute=2)
    await _inherited("show", name="caused_by")
    assert table.final()[0]["status"] == "accepted"


async def test_a_follow_drops_the_copys_relation_fields_and_keeps_its_own(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="blocks", inverse="unblocked_by", usage_notes="Release blockers.")
    assert table.final()[0]["inverse"] == "unblocked_by"
    clock[0] = clock[0].replace(minute=1)
    out = await _inherited("follow", name="blocks")
    assert out.consequence == (
        "blocks: the seed's fields apply in eng; memory-facts use does not change."
    )
    [row] = table.final()
    assert (row["status"], row["inverse"], row["usage_notes"]) == (
        "follows",
        "",
        "Release blockers.",
    )
    assert (out.previous.copy_of, out.entry.copy_of, out.entry.inverse) == (
        "seed",
        None,
        "blocked_by",
    )
    with pytest.raises(ValidationError) as refused:
        await _inherited("follow", name="blocks")
    assert refused.value.message == (
        "Not changed: eng does not keep a copy of blocks; it already follows the seed."
    )
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "not_copied",
        "action",
    )


async def test_a_hidden_term_that_keeps_no_copy_has_none_to_follow(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when the follow of a hidden seed relation that keeps no copy says to show it
    first, after which the follow is refused again."""
    await _inherited("hide", name="fixes")
    with pytest.raises(ValidationError) as refused:
        await _inherited("follow", name="fixes")
    assert refused.value.message == (
        "Not changed: eng does not keep a copy of fixes; it already follows the seed."
    )
    assert refused.value.extra["reason"] == "not_copied"


async def test_a_hidden_copy_is_shown_before_it_follows(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    await _register(name="blocks", inverse="unblocked_by")
    clock[0] = clock[0].replace(minute=1)
    await _inherited("hide", name="blocks")
    with pytest.raises(ValidationError) as refused:
        await _inherited("follow", name="blocks")
    assert refused.value.message == (
        "Not changed: blocks is hidden in eng; show it first, then follow the seed."
    )
    with pytest.raises(ValidationError) as refused:
        await _inherited("show", name="fixes")
    assert refused.value.message == "Not changed: fixes is not hidden in eng."


@pytest.mark.parametrize(
    "action", ["use_for_memory_facts", "stop_using_for_memory_facts", "inherit_memory_facts"]
)
async def test_a_memory_facts_action_on_a_pending_copy_is_refused(
    table: Ontology, fleet: list[int], action: str
) -> None:
    """Fails when a memory-facts action stores a live status over a pending copy, which
    would make the unreviewed copy apply without the checks its register runs."""
    await _register(name="blocks", status="pending", inverse="unblocked_by")
    with pytest.raises(ValidationError) as refused:
        await _inherited(action, name="blocks")
    assert refused.value.message == (
        "Not changed: blocks is pending in eng; accept it with namespace.register_ontology, "
        "or drop the copy with follow, then choose its memory-facts use."
    )
    assert (refused.value.extra["reason"], refused.value.extra["field"]) == (
        "pending_copy",
        "action",
    )
    [row] = table.final()
    assert row["status"] == "pending"
    assert len(table.ch.inserted("namespace_ontology")) == 1


async def test_a_pending_copy_hidden_and_shown_is_pending_again(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    """Fails when Show accepts a pending copy a Hide turned off, or a memory-facts action
    on the hidden copy stores a status Show would then accept: the unreviewed copy's fields
    would apply without the checks its register runs."""
    await _register(name="blocks", status="pending", inverse="unblocked_by")
    clock[0] = clock[0].replace(minute=1)
    hidden = await _inherited("hide", name="blocks")
    assert table.final()[0]["status"] == "tombstoned_pending"
    assert (hidden.entry.hidden, hidden.entry.copy_of, hidden.entry.memory_facts) == (
        True,
        "seed",
        False,
    )
    with pytest.raises(ValidationError) as refused:
        await _inherited("use_for_memory_facts", name="blocks")
    assert refused.value.message == (
        "Not changed: blocks is a hidden pending copy in eng; show it, accept it with "
        "namespace.register_ontology or drop the copy with follow, then choose its "
        "memory-facts use."
    )
    assert refused.value.extra["reason"] == "pending_copy"
    clock[0] = clock[0].replace(minute=2)
    shown = await _inherited("show", name="blocks")
    assert shown.consequence == (
        "blocks is pending in eng again, as it was before it was hidden; accept it or follow "
        "the seed to apply it."
    )
    [row] = table.final()
    assert (row["status"], row["inverse"]) == ("pending", "unblocked_by")
    assert (shown.entry.status, shown.entry.memory_facts, shown.entry.copy_of) == (
        "pending",
        False,
        "seed",
    )


@pytest.mark.parametrize(
    ("kind", "action", "reason", "message"),
    [
        (
            "relation_verb",
            "hide",
            "not_inherited",
            "Not changed: depends_on is eng's own term; retire it with "
            "namespace.register_ontology.",
        ),
        (
            "relation_verb",
            "show",
            "not_inherited",
            "Not changed: depends_on is eng's own term; restore it with "
            "namespace.register_ontology.",
        ),
        (
            "relation_verb",
            "follow",
            "not_inherited",
            "Not changed: depends_on is eng's own term; it follows nothing.",
        ),
        (
            "relation_verb",
            "use_for_memory_facts",
            "memory_facts_seed_only",
            "Not changed: depends_on is registered by eng; it is always used for memory facts "
            "while accepted.",
        ),
        (
            "entity_type",
            "stop_using_for_memory_facts",
            "memory_facts_seed_only",
            "Not changed: memory-facts use applies to relations from the seed only, and "
            "depends_on is eng's entity type.",
        ),
    ],
)
async def test_an_own_term_is_retired_and_restored_by_the_register(
    table: Ontology, fleet: list[int], kind: str, action: str, reason: str, message: str
) -> None:
    await _register(kind=kind, name="depends_on")
    with pytest.raises(ValidationError) as refused:
        await _inherited(action, kind=kind, name="depends_on")
    assert (refused.value.message, refused.value.extra["reason"]) == (message, reason)
    assert fleet == []  # refused before the gate
    with pytest.raises(ValidationError) as refused:
        await _inherited("hide", name="unknown_verb")
    assert refused.value.message == "Not changed: eng inherits no term unknown_verb."


async def test_an_action_over_a_term_changed_since_the_read_is_refused(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    [listed] = await _list(names=["blocks"], status=None)
    assert listed.sha256 == "absent"
    await _register(name="blocks", usage_notes="Release blockers.")
    with pytest.raises(PreconditionFailedError):
        await _inherited("hide", name="blocks", if_match_sha256=listed.sha256)
    [fresh] = await _list(names=["blocks"], status=None)
    clock[0] = clock[0].replace(minute=1)
    assert (await _inherited("hide", name="blocks", if_match_sha256=fresh.sha256)).written


@pytest.mark.parametrize(("action", "reason"), [("show", "not_hidden"), ("follow", "not_copied")])
async def test_a_stale_digest_answers_409_before_a_refusal_of_the_state_it_finds(
    table: Ontology, fleet: list[int], action: str, reason: str
) -> None:
    """Fails when an action sent over a term changed since it was read is refused for the
    state it finds, which the caller never saw, before the 409 that says who changed it,
    as a register's status change is."""
    [listed] = await _list(names=["blocks"], status=None)
    await _register(name="blocks", usage_notes="Release blockers.")
    with pytest.raises(PreconditionFailedError):
        await _inherited(action, name="blocks", if_match_sha256=listed.sha256)
    [fresh] = await _list(names=["blocks"], status=None)
    with pytest.raises(ValidationError) as refused:
        await _inherited(action, name="blocks", if_match_sha256=fresh.sha256)
    assert refused.value.extra["reason"] == reason


async def test_an_action_that_makes_a_row_count_past_the_relation_limit_is_refused(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    counted: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an action stores a row that counts toward `knowledge_relations_max`
    past it, as a register of that row may not."""
    monkeypatch.setattr(settings, "knowledge_relations_max", 16)
    await _inherited("hide", name="blocks")  # a hidden row counts nothing
    await _register(name="fixes", usage_notes="Bug fixes.")  # a row that applies counts
    for i in range(15):
        await _register(name=f"verb_{i}")
    for action, name in (("use_for_memory_facts", "caused_by"), ("show", "blocks")):
        with pytest.raises(ValidationError) as refused:
            await _inherited(action, name=name)
        assert refused.value.extra == {"reason": "relations_max", "count": 16, "limit": 16}
    # A change of a row that counts already adds none, and a hide frees a place.
    clock[0] = clock[0].replace(minute=1)
    assert (await _inherited("stop_using_for_memory_facts", name="fixes")).written
    clock[0] = clock[0].replace(minute=2)
    await _inherited("hide", name="fixes")
    assert (await _inherited("use_for_memory_facts", name="caused_by")).written


async def test_a_save_that_sends_the_seeds_description_back_stores_none(
    table: Ontology, fleet: list[int], clock: list[datetime], counted: list[dict[str, Any]]
) -> None:
    """Fails when a save that sends back the description the list serves, as the dashboard
    and `loom ontology set` do, stores the seed's text in the row, which then no longer
    follows a change of the seed's."""
    seed = SEED_BY_NAME["caused_by"].description
    await _inherited("use_for_memory_facts", name="caused_by")
    [listed] = await _list(names=["caused_by"], status=None)
    assert listed.description == seed
    clock[0] = clock[0].replace(minute=1)
    saved = await _register(
        name="caused_by",
        description=listed.description,
        usage_notes="Root causes.",
        if_match_sha256=listed.sha256,
    )
    [row] = table.final()
    assert (row["status"], row["description"], row["usage_notes"]) == (
        "accepted",
        "",
        "Root causes.",
    )
    assert saved.entry.description == seed
    # Sent back alone, it changes nothing; a first save of a seed relation stores none too.
    assert not (await _register(name="caused_by", description=seed)).written
    fixes = SEED_BY_NAME["fixes"].description
    await _register(name="fixes", description=fixes, usage_notes="Bug fixes.")
    assert {r["name"]: r["description"] for r in table.final()}["fixes"] == ""


async def test_a_change_that_brings_back_a_taken_spelling_is_refused(
    table: Ontology, fleet: list[int], clock: list[datetime], counted: list[dict[str, Any]]
) -> None:
    # Show brings back `references`' words, one of which an entity type now holds.
    await _inherited("hide", name="references")
    await _entity(name="RelatedTo")
    with pytest.raises(ValidationError) as refused:
        await _inherited("show", name="references")
    assert refused.value.message == (
        "Not changed: references would match the same words (related_to) as entity type "
        "RelatedTo in eng; retire RelatedTo first, or keep references hidden."
    )
    assert refused.value.extra == {
        "reason": "relation_spelling_taken",
        "field": "action",
        "spelling": "related_to",
        "other": "RelatedTo",
        "other_kind": "entity_type",
        "other_origin": "namespace",
    }
    # Use stores the inverse `causes` as another seed relation memory facts use does.
    await _inherited("use_for_memory_facts", name="caused_by")
    await _register(name="blocks", aliases=["causing"])
    with pytest.raises(ValidationError) as refused:
        await _inherited("use_for_memory_facts", name="blocks")
    assert refused.value.message == (
        "Not changed: blocks would store its alias causing as caused_by does, which memory "
        "facts use in eng; stop using caused_by for memory facts first, or keep blocks unused."
    )
    assert (refused.value.extra["other"], refused.value.extra["other_origin"]) == (
        "caused_by",
        "seed",
    )


async def test_a_spelling_a_pending_copy_holds_is_freed_by_a_hide(
    table: Ontology, fleet: list[int], clock: list[datetime], counted: list[dict[str, Any]]
) -> None:
    """Fails when the refusal tells the admin to stop using a pending copy for memory facts,
    which Stop using refuses (`pending_copy`): a hide frees the copy's spellings."""
    await _register(name="blocks", status="pending", aliases=["causing"])
    with pytest.raises(ValidationError) as refused:
        await _inherited("use_for_memory_facts", name="caused_by")
    assert refused.value.message == (
        "Not changed: caused_by would store its inverse causes as blocks does, a pending copy "
        "in eng; hide blocks first, or keep caused_by unused."
    )
    assert (refused.value.extra["other"], refused.value.extra["other_origin"]) == (
        "blocks",
        "seed",
    )
    clock[0] = clock[0].replace(minute=1)
    await _inherited("hide", name="blocks")
    assert (await _inherited("use_for_memory_facts", name="caused_by")).written


async def test_a_seed_relation_holding_the_words_is_hidden_not_retired(
    table: Ontology, fleet: list[int], clock: list[datetime]
) -> None:
    # Once a copy of references drops the seed's alias related_to, a copy of blocks may take
    # it; following the seed again would bring it back.
    await _register(name="references", inverse="cited_by", aliases=[])
    clock[0] = clock[0].replace(minute=1)
    await _register(name="blocks", aliases=["related_to"])
    with pytest.raises(ValidationError) as refused:
        await _inherited("follow", name="references")
    assert refused.value.message == (
        "Not changed: references would match the same words (related_to) as the seed relation "
        "blocks in eng; hide blocks first, or keep references as its copy."
    )
    assert (refused.value.extra["other"], refused.value.extra["other_origin"]) == (
        "blocks",
        "seed",
    )


async def test_the_audit_subject_holds_the_layer_state_before_and_after(
    table: Ontology, fleet: list[int], counted: list[dict[str, Any]]
) -> None:
    for dry_run in (True, False):
        out = await _inherited("use_for_memory_facts", name="caused_by", dry_run=dry_run)
        subject = ontology_inherited.set_inherited_audit_subject(
            out.model_copy(), out.model_dump(mode="json")
        )
        assert (subject["action"], subject["dry_run"], subject["written"]) == (
            "use_for_memory_facts",
            dry_run,
            not dry_run,
        )
        assert subject["layer"] == "namespace"
        before, after = subject["before"], subject["after"]
        assert (before["memory_facts"], after["memory_facts"]) == (False, True)
        assert (before["memory_facts_own"], after["memory_facts_own"]) == (False, True)
        assert "description" not in after


async def test_the_code_ref_rows_are_written_once_the_claim_is_released(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    ref_rows: RefRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an action writes the term's code-ref rows under the namespace's
    vocabulary claim: other saves of the namespace would wait on the refs leases too."""
    await _register(name="blocks", code_refs=[f"acme/billing:{BLOCKER}"])
    claims = memory_claims(monkeypatch)
    held: list[bool] = []
    recorded = ontology_refs.write_entry_rows

    async def write(*args: Any, **kw: Any) -> None:
        held.append(ontology_lease.lease_name("acme", "eng") in claims.held)
        await recorded(*args, **kw)

    monkeypatch.setattr(ontology_refs, "write_entry_rows", write)
    clock[0] = clock[0].replace(minute=1)
    await _inherited("hide", name="blocks")
    assert held == [False]
    assert ref_rows.writes[-1] == ("relation_verb/blocks", [], [f"code-{READ}"])


async def test_a_hide_and_a_show_take_the_relations_code_ref_rows_with_them(
    table: Ontology,
    fleet: list[int],
    clock: list[datetime],
    refs: Refs,
    ref_rows: RefRows,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an action leaves the term's code-ref rows as they were: a hidden
    relation's refs would still be followed, and a shown one's would stay tombstoned."""
    await _register(name="blocks", code_refs=[f"acme/billing:{BLOCKER}"])
    assert table.final()[0]["code_refs"] == [BLOCKER_REF]
    # The row the register's writer left, as a check found it.
    ref_rows.put(
        ref_row(
            BLOCKER_REF,
            kind="relation_verb",
            name="blocks",
            code_namespace=f"code-{READ}",
            shown_state="changed",
        )
    )
    Leases(monkeypatch)

    async def not_erased(_org: str, _cns: str) -> bool:
        return False

    monkeypatch.setattr(ontology_refs.erasing, "being_erased", not_erased)
    monkeypatch.setattr(ontology_refs, "write_entry_rows", WRITE_ENTRY_ROWS)
    clock[0] = clock[0].replace(minute=1)
    hidden = await _inherited("hide", name="blocks")
    [kept] = ref_rows.final()
    assert kept["tombstoned_at"] is not None and kept["kept_for_restore"] == 1
    assert (ref_rows.live(), hidden.entry.refs) == ([], [])
    clock[0] = clock[0].replace(minute=2)
    shown = await _inherited("show", name="blocks")
    [back] = ref_rows.live()
    assert (back["declared"], back["shown_state"]) == (BLOCKER_REF, "changed")
    # The answer serves the row the show brought back.
    assert [(r.declared, r.state) for r in shown.entry.refs] == [(BLOCKER_REF, "changed")]


@pytest.fixture
def verbs(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The stored verbs read, as `relation_verbs` answers them, and each read's arguments."""
    reads: list[dict[str, Any]] = []
    rows = [
        {"relation": "deploy_to", "memories": 9, "triples": 12, "sample_ids": []},
        {"relation": "page", "memories": 4, "triples": 5, "sample_ids": []},
    ]

    async def relation_verbs(org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        reads.append(kw)
        return rows[: kw["limit"]]

    async def kinds(org: str) -> dict[str, str]:
        return {"eng": "memory", "shop": "code"}

    monkeypatch.setattr(ontology_inherited.namespace_tune, "relation_verbs", relation_verbs)
    monkeypatch.setattr(ontology_inherited.namespace_kinds, "kind_map", kinds)
    return reads


def _verbs(**fields: Any) -> Any:
    body = {"org": "acme", "namespace": "eng", **fields}
    return ontology_inherited.handle_namespace_ontology_verbs(NamespaceOntologyVerbsInput(**body))


async def test_the_verbs_outside_the_vocabulary_leave_out_every_form_it_holds(
    table: Ontology, fleet: list[int], verbs: list[dict[str, Any]]
) -> None:
    await _register(name="depends_on", aliases=["relies_on"])
    out = await _verbs(limit=1)
    assert [(v.stored, v.facts, v.memories) for v in out.verbs] == [("deploy_to", 12, 9)]
    assert out.truncated and out.skipped is None
    [read] = verbs
    assert (read["min_rows"], read["per"], read["limit"], read["scope"]) == (
        2,
        1,
        2,
        WHOLE_NAMESPACE,
    )
    # Own verbs and every seed relation's spellings, used for memory facts or not.
    spelled = ("depends_on", "relies_on", "blocks", "blocked_by", "related_to")
    assert {stored_form(s) for s in spelled} <= set(read["exclude"])
    assert not (await _verbs(limit=5)).truncated


async def test_a_seed_relations_stored_row_keeps_every_seed_spelling_out_of_the_verbs(
    table: Ontology, fleet: list[int], clock: list[datetime], verbs: list[dict[str, Any]]
) -> None:
    """Fails when a row that follows the seed's relation fields (hidden, not used, or given
    only a description) excludes the relation's name alone, though no row excluded its
    inverse and aliases too."""
    await _inherited("hide", name="blocks")
    await _inherited("stop_using_for_memory_facts", name="caused_by")
    await _register(name="references", description="Cites another item.")
    await _verbs(limit=1)
    [read] = verbs
    spelled = (
        *("blocks", "blocked_by", "caused_by", "causes"),
        *("references", "referenced_by", "related_to"),
    )
    assert {stored_form(s) for s in spelled} <= set(read["exclude"])


async def test_the_verbs_read_nothing_at_limit_0_or_outside_a_memory_namespace(
    table: Ontology, verbs: list[dict[str, Any]]
) -> None:
    out = await _verbs(limit=0, stored_form_of=["Deployed to", "causes"])
    assert (out.verbs, out.stored_forms) == ([], {"Deployed to": "deploy_to", "causes": CAUSES})
    shop = await ontology_inherited.handle_namespace_ontology_verbs(
        NamespaceOntologyVerbsInput(org="acme", namespace="shop")
    )
    assert (shop.skipped, shop.verbs) == ("not_memory", [])
    assert verbs == []


async def test_a_decision_relation_is_never_hidden(table: Ontology, fleet: list[int]) -> None:
    with pytest.raises(ValidationError) as refused:
        await _inherited("hide", name="supersedes")
    assert refused.value.extra["reason"] == "relation_reserved"
    assert fleet == []  # refused before the gate
    assert table.final() == []
    # Show is refused only as for any seed relation that is not hidden.
    with pytest.raises(ValidationError) as shown:
        await _inherited("show", name="supersedes")
    assert shown.value.extra["reason"] == "not_hidden"


async def test_the_consequence_counts_facts_once_the_claim_is_released(
    table: Ontology, fleet: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a change reads the namespace's facts while it holds the vocabulary claim,
    which every other save of the namespace waits on."""
    claims = memory_claims(monkeypatch)
    held: list[set[str]] = []

    async def counts(*_: Any, **__: Any) -> dict[str, int]:
        held.append(set(claims.held))
        return {CAUSES: 8}

    monkeypatch.setattr(ontology_inherited.namespace_tune, "relation_form_counts", counts)
    out = await _inherited("use_for_memory_facts", name="caused_by")
    assert out.written and "8 stored facts written as causes" in out.consequence
    assert claims.taken and held == [set()]


async def test_the_org_layers_memory_facts_consequence_counts_no_facts(
    table: Ontology, fleet: list[int], counted: list[dict[str, Any]]
) -> None:
    """Fails when the org layer's Use or Stop using counts stored facts: the org layer holds
    none, so its dry run would say 0 for facts each namespace that follows the org's use
    reads differently, above the reach that counts those namespaces."""
    used = await _inherited("use_for_memory_facts", name="caused_by", namespace=ORG_LAYER)
    assert used.consequence == (
        "caused_by is used for memory facts in org acme; facts written as causes read as "
        "caused_by, the other way."
    )
    stopped = await _inherited(
        "stop_using_for_memory_facts", name="caused_by", namespace=ORG_LAYER, dry_run=True
    )
    assert stopped.consequence == (
        "caused_by is no longer used for memory facts in org acme; facts keep their verb, so "
        "facts written as causes no longer read as caused_by."
    )
    assert counted == []


async def test_the_org_layers_stop_using_of_an_unused_relation_names_what_the_org_can_send(
    table: Ontology, fleet: list[int], counted: list[dict[str, Any]]
) -> None:
    """Fails when the org layer's Stop using of a seed relation it does not use says
    inherit_memory_facts gives the choice back, an action org.set_inherited_ontology
    refuses: the org then holds the seed's default, which only its Use changes. Fails too
    when it counts stored facts, which the org layer holds none of."""
    stays = await _inherited("stop_using_for_memory_facts", name="blocks", namespace=ORG_LAYER)
    assert stays.written and stays.folds == []
    assert stays.consequence == (
        "blocks stays not used for memory facts in org acme, the seed's default; "
        "use_for_memory_facts uses it where a namespace chose none."
    )
    assert counted == []


def _org_row(kind: str, name: str, **fields: Any) -> dict[str, Any]:
    """A row of the org layer of acme, accepted."""
    return {
        **stored_row(kind, name, **fields),
        "org": "acme",
        "namespace": ORG_LAYER,
        "created_at": T0,
        "updated_at": T0,
        "created_by": "",
        "source": "",
    }


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        (
            "relation_verb",
            "Not changed: depends_on is registered by org acme; it is always used for memory "
            "facts while accepted.",
        ),
        (
            "entity_type",
            "Not changed: memory-facts use applies to relations from the seed only, and "
            "depends_on is org acme's entity type.",
        ),
    ],
)
async def test_a_memory_facts_action_on_an_org_term_names_the_org_that_registered_it(
    table: Ontology, fleet: list[int], kind: str, message: str
) -> None:
    """Fails when the refusal says eng registered a term the org did, or says an org
    entity type is used for memory facts."""
    await table.ch.insert("loom.namespace_ontology", [_org_row(kind, "depends_on")])
    with pytest.raises(ValidationError) as refused:
        await _inherited("use_for_memory_facts", kind=kind, name="depends_on")
    assert (refused.value.message, refused.value.extra["reason"]) == (
        message,
        "memory_facts_seed_only",
    )


async def test_an_org_term_holding_a_spelling_a_change_brings_back_is_named_the_orgs(
    table: Ontology, fleet: list[int], clock: list[datetime], counted: list[dict[str, Any]]
) -> None:
    """Fails when an org term that holds a spelling a show or a use brings back is named a
    seed relation or eng's own term, with `other_origin` to match: a hide in eng frees it,
    never a retire."""
    await _inherited("hide", name="references")
    await table.ch.insert(
        "loom.namespace_ontology",
        [_org_row("entity_type", "RelatedTo"), _org_row("relation_verb", "causing")],
    )
    clock[0] = clock[0].replace(minute=1)
    with pytest.raises(ValidationError) as refused:
        await _inherited("show", name="references")
    assert refused.value.message == (
        "Not changed: references would match the same words (related_to) as the org entity "
        "type RelatedTo in eng; hide RelatedTo first, or keep references hidden."
    )
    assert (refused.value.extra["other"], refused.value.extra["other_origin"]) == (
        "RelatedTo",
        "org",
    )
    # memory facts use the org's verb `causing`, stored as caused_by's inverse `causes` is
    with pytest.raises(ValidationError) as refused:
        await _inherited("use_for_memory_facts", name="caused_by")
    assert refused.value.message == (
        "Not changed: caused_by would store its inverse causes as the org relation causing "
        "does in eng; hide causing first, or keep caused_by unused."
    )
    assert (refused.value.extra["other"], refused.value.extra["other_origin"]) == (
        "causing",
        "org",
    )
