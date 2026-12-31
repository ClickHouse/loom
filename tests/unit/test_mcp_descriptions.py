"""The tool texts an agent reads before it serves a discussion decision say to present
an unconfirmed one as a lead and name where the person confirms it: the decision itself
(its Unconfirmed label) or `loom review show <memory_id>`, since a review queue page of
the default window need not hold it. `namespace.register_ontology` names the vocabulary
fields an entry takes, `facts.traverse` says what a closure walks and what it does not,
the facts reads say first that they take relation names and that a type filter includes
subtypes, `namespace.confirm_ontology` says what a confirmation records, and
`namespace.try_ontology` what it shows; the `loom_op` catalog shows
`namespace.export_ontology`'s first sentence uncut. `memory.delete`, `memory.clear` and
`memory.apply` say the value they remove stays refused, and `memory.restore` that it
reverses no delete, with its `if_superseded_by` kept on the compact profile. The
`namespace.worklist` texts name the first kind of the worklist's fixed order."""

from __future__ import annotations

import asyncio

import pytest

from server.memory.domain.worklist import KINDS
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_op, mcp_tools
from server.transport.mcp_descriptions import (
    ASSISTANT_TOOL_DESCRIPTIONS,
    ATOMIC_TOOL_DESCRIPTIONS,
    EMPTY_RESULT_RULE,
    TOOL_DESCRIPTIONS,
    UNCONFIRMED_LEADS,
)
from server.transport.mcp_op import _INSTEAD

SHOW = "loom review show <memory_id>"
LABEL = "Unconfirmed label"


def _search_text() -> str:
    return next(
        t["description"]
        for t in mcp_tools._synthetic_tool_descriptors_core()
        if t["name"] == "loom_search"
    )


def test_the_sentence_names_the_command_and_the_label() -> None:
    assert SHOW in UNCONFIRMED_LEADS and LABEL in UNCONFIRMED_LEADS
    assert "lead" in UNCONFIRMED_LEADS and "speaker and time" in UNCONFIRMED_LEADS


@pytest.mark.parametrize("op", ["decision.precedents", "context.pack"])
def test_the_decision_reading_ops_carry_it(op: str) -> None:
    assert TOOL_DESCRIPTIONS[op].endswith(UNCONFIRMED_LEADS)


def test_loom_search_carries_it() -> None:
    assert _search_text().endswith(UNCONFIRMED_LEADS)


@pytest.mark.parametrize("toolset", ["core", "coding", "atomic", "context"])
def test_every_listing_with_loom_search_serves_it(toolset: str) -> None:
    tools = asyncio.run(mcp_tools._tools_descriptor(toolset=toolset))
    search = next(t for t in tools if t["name"] == "loom_search")
    assert SHOW in search["description"]


def test_a_review_an_agent_tries_names_where_the_person_reviews_it() -> None:
    text = _INSTEAD["decision.review"]
    assert SHOW in text and LABEL in text
    assert "only a person" in text


def test_loom_search_says_an_empty_result_is_not_absence() -> None:
    """An agent reads the rule before it says nothing exists: the sentence the summary
    ends with, and where to look first."""
    assert "not evidence of absence" in EMPTY_RESULT_RULE
    assert "coverage.summary" in EMPTY_RESULT_RULE
    assert EMPTY_RESULT_RULE in _search_text()


def test_register_ontology_names_the_vocabulary_fields_agents_are_told() -> None:
    assert TOOL_DESCRIPTIONS["namespace.register_ontology"] == (
        "Register an entity type or relation verb for a namespace's graph, with usage notes "
        "agents are told, code refs (<repo>:<path>#<Symbol>), aliases and transitive (admin)."
    )


def test_try_ontology_says_what_it_shows_and_that_it_reads_no_memory() -> None:
    assert TOOL_DESCRIPTIONS["namespace.try_ontology"] == (
        "Show which team vocabulary terms a prompt, or a read of a file, would give an agent, "
        "with the exact text; reads no memory."
    )


def test_traverse_says_a_closure_walks_memories_not_code() -> None:
    # Fails when an agent asked for a code dependency is not sent to the code ops, or the
    # assistant, which has neither code.impact nor code.callers, is sent to them.
    closure = (
        "`closure` follows one transitive relation from the seed in one direction, out (what "
        "it reaches) or in (what reaches it), with the chain of stored facts behind each "
        "node; it walks facts recorded in memories, not code imports: for code dependencies "
        "use {}"
    )
    assert TOOL_DESCRIPTIONS["facts.traverse"].endswith(
        closure.format("code.impact or code.callers.")
    )
    assistant = ASSISTANT_TOOL_DESCRIPTIONS["facts.traverse"]
    assert assistant.endswith(closure.format("code.symbol, which leads with the callers."))


@pytest.mark.parametrize(
    ("op", "first"),
    [
        (
            "facts.list",
            "Facts from the entity graph; relation takes a registered name, alias or inverse, "
            "and a type filter includes subtypes.",
        ),
        (
            "facts.traverse",
            "Walk the fact graph N hops out from a seed entity; relations take a name, an alias "
            "or an inverse, and node_types include subtypes.",
        ),
        (
            "facts.related",
            "The entities that share a relation with entity, ranked by co-occurrence; "
            "neighbor_type takes a type name or alias and includes subtypes.",
        ),
    ],
)
def test_the_facts_reads_say_first_what_their_names_and_types_take(op: str, first: str) -> None:
    # An agent reads a tool's first sentence first: it learns there that a relation takes
    # an alias or the inverse and that a type takes its subtypes.
    assert TOOL_DESCRIPTIONS[op].startswith(first)


def test_confirm_ontology_says_it_records_the_commits_read() -> None:
    assert TOOL_DESCRIPTIONS["namespace.confirm_ontology"] == (
        "Confirm that a possibly stale team vocabulary term still matches its code, at the "
        "commits you read (admin)."
    )


def test_the_catalog_shows_export_ontology_s_sentence_uncut() -> None:
    # Fails when the sentence passes the 140 characters `_purpose` keeps: the `loom_op`
    # catalog then cuts it with "…".
    op = OPERATIONS_BY_NAME["namespace.export_ontology"]
    assert mcp_op._purpose(op) == TOOL_DESCRIPTIONS["namespace.export_ontology"]


def test_no_text_says_a_delete_can_be_undone() -> None:
    # Fails when a text an agent reads before it deletes promises a restore: memory.delete,
    # memory.clear and a delete through memory.apply refuse the value they remove
    # (docs/architecture/memory-consent.md).
    for text in (TOOL_DESCRIPTIONS["memory.delete"], ATOMIC_TOOL_DESCRIPTIONS["memory.delete"]):
        assert "its value stays refused" in text
        assert "14-day" not in text and "recover" not in text and "undo exists" not in text
    assert TOOL_DESCRIPTIONS["memory.delete"].startswith(
        "WHAT: Tombstone a memory by key (no undo: its value stays refused)."
    )
    clear = TOOL_DESCRIPTIONS["memory.clear"]
    assert "with no undo: each value stays refused." in clear
    # A cleared value cannot be saved again, so a clear is no reset.
    assert "reset" not in clear
    # No listing holds memory.apply: an agent reads its first sentence, in loom_op's help.
    help_row = next(
        row for row in mcp_op.catalog("memory.apply")["ops"] if row["op"] == "memory.apply"
    )
    assert help_row["purpose"].endswith("a delete has no undo: each value stays refused.")
    restore = TOOL_DESCRIPTIONS["memory.restore"]
    assert "A delete or a clear is not undone: its value stays refused." in restore
    assert "Undo a delete" not in restore
    # A conflict drop and a duplicate resolve are a person's, and both restore.
    assert "automatic tombstone" not in restore
    # MCP does not serve memory.delete_version, whose field this is.
    assert "withdraw_version" not in restore


@pytest.mark.parametrize(
    ("question", "op"),
    (
        ("assign a review owner to a document", "stewardship.assign"),
        ("schedule a memory review", "stewardship.assign"),
        ("who should check whether this memory is still accurate", "stewardship.get"),
        ("who reviewed the last version", "stewardship.get"),
        ("show memories and documents due for review", "stewardship.list"),
        ("what do I need to review", "namespace.worklist"),
    ),
)
def test_find_a_review_owner_without_knowing_the_term_stewardship(question: str, op: str) -> None:
    first = mcp_op.catalog(question, toolset="coding")["ops"][0]
    assert first["op"] == op


@pytest.mark.parametrize("op", ("stewardship.assign", "stewardship.get", "stewardship.review"))
def test_review_help_identifies_the_memory_writer_even_when_agent_is_defaulted(op: str) -> None:
    help_row = next(row for row in mcp_op.catalog(op, toolset="coding")["ops"] if row["op"] == op)
    assert "pass the memory writer's agent and key" in help_row["purpose"]


def test_the_compact_listing_keeps_the_refusal_and_the_restore_precondition() -> None:
    # Fails when the compact profile cuts what an agent needs before the call: that a
    # clear's values stay refused, that a restore undoes no delete, and `if_superseded_by`.
    tools = {
        t["name"]: t["description"]
        for t in asyncio.run(mcp_tools._tools_descriptor(schema_profile="compact", toolset="all"))
    }
    assert "each value stays refused" in tools["loom_memory_clear"]
    restore = tools["loom_memory_restore"]
    assert "its value stays refused" in restore
    assert restore.endswith(
        "`if_superseded_by` restores only a row still retired behind that memory."
    )


def test_the_worklist_texts_name_the_first_kind_of_the_fixed_order() -> None:
    """Fails when `KINDS` is reordered and a `namespace.worklist` text still says the
    fixed order starts with another kind. The core text names the first kind in a code
    span; the assistant text, whose code spans name served fields alone, in words."""
    first = KINDS[0].kind
    core = TOOL_DESCRIPTIONS["namespace.worklist"]
    assert f"a fixed order that starts with `{first}`" in core
    words = first.replace("_", " ")
    assistant = ASSISTANT_TOOL_DESCRIPTIONS["namespace.worklist"]
    assert f"a fixed order that starts with the {words}" in assistant
