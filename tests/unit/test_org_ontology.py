"""The org vocabulary ops (`org_ontology`, `ops_org_ontology`): each is an org admin's,
reads no namespace grant, takes the identity every client sends without refusing it, runs
its namespace op in the org layer with only the fields it was sent, refuses what only a
namespace sets, words a refusal of the namespace core for the org, and answers every row of
an org plan or apply with where it reaches."""

from __future__ import annotations

import re
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic.fields import FieldInfo

from server.core.errors import ValidationError
from server.identity.api import models_org_ontology as models
from server.identity.api.models_namespace_catalog import (
    NamespaceListOntologyOutput,
    NamespaceRegisterOntologyInput,
    _OntologyEntry,
)
from server.identity.api.models_ontology_files import (
    ExportPartial,
    NamespaceApplyOntologyOutput,
    NamespaceExportOntologyOutput,
    NamespacePlanOntologyOutput,
    PlanRow,
)
from server.identity.api.models_ontology_inherited import NamespaceSetInheritedOntologyInput
from server.identity.app import namespace_ontology, ontology_inherited, org_ontology
from server.identity.domain import ontology_reach
from server.identity.domain.ontology_layers import ORG_LAYER, SEED_BY_NAME, Refused, Term
from server.identity.domain.ontology_reach import Candidate
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.reply_shape import ReplyResume

ORG_OPS = (
    "org.apply_ontology",
    "org.export_ontology",
    "org.list_ontology",
    "org.plan_ontology",
    "org.register_ontology",
    "org.set_inherited_ontology",
)


@pytest.mark.parametrize("name", ORG_OPS)
def test_each_org_op_is_an_org_admins_and_reads_no_namespace_grant(name: str) -> None:
    op = OPERATIONS_BY_NAME[name]
    assert (op.required_role, op.skip_namespace_authz) == (Role.ORG_ADMIN, True)
    assert "namespace" not in op.input_model.model_fields


@pytest.mark.parametrize("name", [n for n in ORG_OPS if OPERATIONS_BY_NAME[n].audit])
def test_each_audited_org_op_files_its_row_under_no_namespace_as_the_org_layer(name: str) -> None:
    """Fails when an org row lands under the reserved namespace, which no audit read
    names, or reads as a namespace's own change."""
    op = OPERATIONS_BY_NAME[name]
    assert op.audit_namespace is not None and op.audit_namespace(None, {}) == "-"
    sent = {"org": "acme", "kind": "relation_verb", "name": "blocks"}
    extra = {
        "org.register_ontology": {},
        "org.set_inherited_ontology": {"action": "hide"},
        "org.apply_ontology": {"document": ""},
    }[name]
    inp = op.input_model.model_validate({**sent, **extra})
    answer = {"previous": None, "entry": {"status": "accepted"}, "applied": {}, "rows": []}
    assert op.audit_subject is not None and op.audit_subject(inp, answer)["layer"] == "org"


@pytest.mark.parametrize("name", ["org.export_ontology", "org.list_ontology", "org.plan_ontology"])
def test_an_org_read_is_fitted_to_its_reply_budget_as_its_namespace_twin(name: str) -> None:
    """Fails when an org admin's agent gets a whole org's list, export or plan over MCP as
    one reply past `mcp_reply_max_chars`: each takes the budget and is fitted by the shape
    of its namespace op, and a cut list or export reads on by replay."""
    from server.transport.reply_budget import shape_of

    op = OPERATIONS_BY_NAME[name]
    twin = OPERATIONS_BY_NAME[name.replace("org.", "namespace.")]
    shape = shape_of(op)
    assert shape is not None and "reply_chars" in op.input_model.model_fields
    resumes = issubclass(twin.input_model, ReplyResume)
    assert issubclass(op.input_model, ReplyResume) == resumes == (shape.resume is not None)


# What each namespace op of the vocabulary needs sent besides its scope.
_NAMESPACE_OPS: dict[str, dict[str, Any]] = {
    "namespace.register_ontology": {"kind": "entity_type", "name": "invoice"},
    "namespace.list_ontology": {},
    "namespace.confirm_ontology": {
        "kind": "entity_type",
        "name": "invoice",
        "seen_commits": ["a" * 12],
    },
    "namespace.try_ontology": {},
    "namespace.set_inherited_ontology": {
        "kind": "relation_verb",
        "name": "blocks",
        "action": "hide",
    },
    "namespace.ontology_verbs": {},
    "namespace.export_ontology": {},
    "namespace.plan_ontology": {"document": "format: loom-ontology/1\n"},
    "namespace.apply_ontology": {"document": "format: loom-ontology/1\n"},
}


@pytest.mark.parametrize("name", sorted(_NAMESPACE_OPS))
async def test_each_namespace_handler_refuses_the_org_layer_again(name: str) -> None:
    """Fails when a namespace op's handler reaches the org layer for a caller that skipped
    the gate, which refuses `_org` to every token: each handler refuses it again, before
    any read, and the org ops reach it through the cores alone."""
    from server.core.errors import AuthInsufficientError

    op = OPERATIONS_BY_NAME[name]
    sent = {"org": "acme", "namespace": ORG_LAYER, **_NAMESPACE_OPS[name]}
    with pytest.raises(AuthInsufficientError, match="reserved"):
        await op.handler(op.input_model.model_validate(sent))


def test_every_namespace_op_of_the_vocabulary_is_checked_for_the_org_layer() -> None:
    """Fails when a namespace op of the vocabulary joins without the case above."""
    scoped = {
        op.name
        for op in OPERATIONS_BY_NAME.values()
        if op.name.startswith("namespace.")
        and "ontology" in op.name
        and "namespace" in op.input_model.model_fields
    }
    assert scoped == set(_NAMESPACE_OPS)


# Each org op's input as `_org_input` builds it from its namespace twin's: the fields it
# drops, the fields it adds or replaces, and whether the transport fits its reply (an input
# whose reply is not fitted takes no reply field).
_ORG_INPUTS: dict[str, tuple[frozenset[str], frozenset[str], bool]] = {
    "org.register_ontology": (
        frozenset({"if_match_inherited_sha256"}),
        frozenset({"dry_run"}),
        False,
    ),
    "org.list_ontology": (frozenset({"origin", "counts"}), frozenset({"with_reach"}), True),
    "org.set_inherited_ontology": (
        frozenset({"if_match_inherited_sha256"}),
        frozenset({"action"}),
        False,
    ),
    "org.export_ontology": (frozenset(), frozenset(), True),
    "org.plan_ontology": (frozenset(), frozenset(), True),
    "org.apply_ontology": (frozenset(), frozenset(), False),
}

# the fields an org input gives its own meaning (`_org_input`'s `described`)
_ORG_WORDED = {
    "org.register_ontology": frozenset({"code_refs", "entity", "if_match_sha256"}),
    "org.set_inherited_ontology": frozenset({"dry_run"}),
}


def _field_shape(f: FieldInfo, described: bool = True) -> tuple[Any, ...]:
    """What a field accepts and how a client sees it; its description only when
    `described`."""
    return (
        f.annotation,
        f.default,
        f.default_factory,
        f.metadata,
        f.json_schema_extra,
        f.alias,
        f.validation_alias,
        f.description if described else None,
        f.examples,
    )


@pytest.mark.parametrize("name", ORG_OPS)
def test_each_org_input_field_is_its_namespace_twins_field(name: str) -> None:
    """Fails when an org input's field differs from the namespace input's it was built
    from: a field the org input inherits from a kept base (`audience`, `include_per_item`,
    a reply field) that the namespace input redeclares with other bounds, or a field
    either gains that the other does not, beyond the org op's declared drops and extras."""
    drop, extra, fitted = _ORG_INPUTS[name]
    org = OPERATIONS_BY_NAME[name].input_model.model_fields
    twin = OPERATIONS_BY_NAME[name.replace("org.", "namespace.")].input_model.model_fields
    unsent = {"namespace", *drop, *(() if fitted else ReplyResume.model_fields)}
    kept = {n: f for n, f in twin.items() if n not in unsent}
    assert set(org) == set(kept) | extra
    # a field the org words itself keeps all but its description
    # (test_an_org_field_it_words_itself_keeps_its_twin_s_bounds)
    worded = _ORG_WORDED.get(name, frozenset())
    differ = [
        n
        for n, f in kept.items()
        if n not in extra
        and _field_shape(org[n], n not in worded) != _field_shape(f, n not in worded)
    ]
    assert differ == []


def test_every_org_op_of_the_vocabulary_names_how_its_input_is_built() -> None:
    """Fails when an org op of the vocabulary joins without the case above."""
    org_ops = {n for n in OPERATIONS_BY_NAME if n.startswith("org.") and "ontology" in n}
    assert set(_ORG_INPUTS) == set(ORG_OPS) == org_ops


def test_an_org_input_takes_the_identity_every_client_sends() -> None:
    """Fails when the org input refuses the `namespace` and `agent` the SDKs and the
    dashboard send with every call."""
    sent = {"org": "acme", "namespace": "billing", "agent": "cli", "kind": "entity_type"}
    listed = models.OrgListOntologyInput.model_validate(sent)
    assert listed.org == "acme" and "namespace" not in listed.model_fields_set


def test_the_namespace_input_holds_only_the_fields_sent_in_the_org_layer() -> None:
    """Fails when a field the org call left out reaches the core as sent, which would
    replace the stored value with the default."""
    sent = models.OrgRegisterOntologyInput(
        org="acme", kind="entity_type", name="invoice", description="A bill.", dry_run=True
    )
    inner = org_ontology._namespace_input(NamespaceRegisterOntologyInput, sent, "dry_run")
    assert inner.namespace == ORG_LAYER
    assert inner.model_fields_set == {"org", "namespace", "kind", "name", "description"}


@pytest.mark.parametrize(
    ("field", "value", "said"),
    [
        ("code_refs", ["r:a.py#Invoice"], "code refs resolve per namespace"),
        ("entity", {"key_pattern": "INV-[0-9]+"}, "entity specs tie records stored per namespace"),
    ],
)
async def test_an_org_term_refuses_what_each_namespace_sets(
    field: str, value: Any, said: str
) -> None:
    sent = models.OrgRegisterOntologyInput(
        org="acme", kind="entity_type", name="invoice", **{field: value}
    )
    with pytest.raises(ValidationError) as refused:
        await org_ontology.handle_org_register_ontology(sent)
    assert refused.value.extra["reason"] == "org_field_not_allowed"
    assert refused.value.extra["field"] == field and refused.value.message.startswith(said)


def _org_register(name: str) -> NamespaceRegisterOntologyInput:
    return NamespaceRegisterOntologyInput(
        org="acme", namespace=ORG_LAYER, kind="relation_verb", name=name
    )


def test_a_register_refusal_at_the_org_layer_names_the_org_and_its_op() -> None:
    """Fails when an org refusal names the reserved namespace or a namespace op, or when
    the org's words replace text inside a term's own name."""
    refused = namespace_ontology._inherited_term(
        _org_register("parent_org"), Refused("inherited_term", "hide")
    )
    assert refused.message == (
        "Not registered: parent_org comes from the seed, and a register does not change its "
        'status; hide it in org acme with org.set_inherited_ontology {action: "hide"}.'
    )
    commands = namespace_ontology._commands(
        {"kind": "relation_verb", "name": "parent_org"}, _org_register("x")
    )
    assert commands["hide"] == ("loom ontology hide parent_org --kind relation_verb --scope org")


def test_a_namespace_refusal_keeps_the_namespace_and_its_op() -> None:
    inp = NamespaceRegisterOntologyInput(
        org="acme", namespace="billing", kind="relation_verb", name="blocks"
    )
    refused = namespace_ontology._inherited_term(inp, Refused("inherited_term", "hide"))
    assert "hide it in billing with namespace.set_inherited_ontology" in refused.message
    assert namespace_ontology._commands({"kind": "relation_verb", "name": "blocks"}, inp)[
        "hide"
    ].endswith("--namespace billing")


def test_a_set_inherited_refusal_at_the_org_layer_names_the_org_register() -> None:
    inp = NamespaceSetInheritedOntologyInput(
        org="acme", namespace=ORG_LAYER, kind="relation_verb", name="blocks", action="hide"
    )
    term = Term(kind="relation_verb", name="blocks", status="pending", origin="seed")
    refused = ontology_inherited._refusal(inp, Refused("pending_copy"), term)
    assert "pending in org acme; accept it with org.register_ontology" in refused.message


@pytest.mark.parametrize(
    ("namespace", "op"),
    [(ORG_LAYER, "org.list_ontology"), ("billing", "namespace.list_ontology")],
)
async def test_an_unread_files_entry_names_the_op_that_served_it(
    monkeypatch: pytest.MonkeyPatch, namespace: str, op: str
) -> None:
    """Fails when an org read's degraded entry names the namespace op, which sends an
    operator, and the CLI's `applied --scope org`, to the wrong op."""
    from server.identity.store import ontology_files as files_store
    from server.observability import degradations

    async def unread(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        raise RuntimeError("down")

    monkeypatch.setattr(files_store, "files", unread)
    degradations.begin()
    listed = await namespace_ontology.listed_files(
        "acme", namespace, None, namespace_ontology.scope_op(namespace, "list_ontology")
    )
    noted = degradations.current()
    assert listed is None and [n.split(" (")[0] for n in noted] == [f"{op}: files_unread"]


def _plan_row(name: str, action: Any) -> PlanRow:
    return PlanRow(kind="entity_type", name=name, action=action, sha256="absent")


def _plan_answer(rows: list[PlanRow]) -> dict[str, Any]:
    return {
        "org": "acme",
        "namespace": ORG_LAYER,
        "rows": rows,
        "totals": {},
        "plan_sha256": "0" * 64,
        "expect": [],
        "types_accepted": 0,
    }


async def test_an_org_apply_answers_the_rows_it_leaves_as_they_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an apply that adds one term and leaves another `same` answers 500 after
    it wrote: a row that changes nothing has no reach of its own, and says so with no
    lines rather than none."""
    from server.identity.app import ontology_plan_apply
    from server.identity.domain import ontology_reach

    answer = _plan_answer([_plan_row("contract", "add"), _plan_row("vendor", "same")])
    asked: list[list[Candidate]] = []

    async def apply(_input: Any, *, before_write: Any) -> NamespaceApplyOntologyOutput:
        term = Candidate("entity_type", "contract", "change", ("contract", "deal"), offered=True)
        await before_write(answer, {("entity_type", "contract"): term})
        return NamespaceApplyOntologyOutput(**answer, applied={"written": 1})

    async def reach(_org: str, candidates: list[Candidate], **_k: Any) -> Any:
        asked.append(candidates)
        part = ontology_reach.Reach(namespaces=2, offered_in=2)
        return ontology_reach.Reach(namespaces=2, per_term={("entity_type", "contract"): part})

    async def readable(*_a: Any, **_k: Any) -> list[str]:
        return []

    monkeypatch.setattr(ontology_plan_apply, "apply", apply)
    monkeypatch.setattr(org_ontology, "org_reach", reach)
    monkeypatch.setattr(org_ontology, "_readable", readable)
    out = await org_ontology.handle_org_apply_ontology(
        models.OrgApplyOntologyInput(org="acme", document="format: loom-ontology/1\n")
    )
    rows = {r.name: r.reach_lines for r in out.rows}
    assert rows["vendor"] == [] and "Extraction offers it in 2 namespaces." in rows["contract"]
    [[candidate]] = asked
    assert (candidate.spellings, candidate.change, candidate.offered) == (
        ("contract", "deal"),
        "add",
        True,
    )


async def test_an_org_plan_that_changes_nothing_answers_no_reach(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.app import ontology_plan_apply

    answer = _plan_answer([_plan_row("vendor", "same")])

    async def plan(_input: Any) -> tuple[NamespacePlanOntologyOutput, dict[Any, Any]]:
        return NamespacePlanOntologyOutput(**answer), {}

    monkeypatch.setattr(ontology_plan_apply, "plan_with_candidates", plan)
    out = await org_ontology.handle_org_plan_ontology(
        models.OrgPlanOntologyInput(org="acme", document="format: loom-ontology/1\n")
    )
    assert out.reach is None and [r.reach_lines for r in out.rows] == [[]]


async def test_an_org_export_records_the_org_layer_as_its_runs_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org export records nothing as its run's read: the gate hands an org op
    no namespace, the document is the org layer's terms, and its answer names no namespace
    the record could read that from."""
    from server.core import request_work
    from server.identity.app import ontology_files
    from server.memory.app import run_reads

    async def export(input: Any) -> NamespaceExportOntologyOutput:
        assert input.namespace == ORG_LAYER
        return NamespaceExportOntologyOutput(
            document="format: loom-ontology/1\n", format="yaml", terms=0, partial=ExportPartial()
        )

    monkeypatch.setattr(ontology_files, "export_ontology", export)
    with request_work.collect_served() as served:
        out = await org_ontology.handle_org_export_ontology(
            models.OrgExportOntologyInput(org="acme")
        )
    op = OPERATIONS_BY_NAME["org.export_ontology"]
    assert run_reads.served_names(op, None, served, out) == {ORG_LAYER}


def test_a_plan_rows_candidates_are_its_terms_once_applied() -> None:
    """Fails when an org plan checks only a term's name for shadowing: a namespace term
    spelled as an alias or an inverse the file adds is shadowed too. A follow of a seed
    relation carries the seed's spellings, which its row does not store; it is offered to
    extraction only once memory facts use it."""
    from server.identity.app import ontology_plan_apply
    from server.identity.domain.ontology_doc import TermEntry
    from server.identity.domain.ontology_plan import Planned

    def entry(kind: str, name: str, layer: Any, **fields: Any) -> TermEntry:
        return TermEntry(kind, name, layer, "", "accepted", None, fields)

    invoice = ("entity_type", "invoice")
    blocks = ("relation_verb", "blocks")
    plan = SimpleNamespace(
        rows=[
            Planned(invoice, "add", result=entry(*invoice, "own", aliases=["bill"])),
            Planned(blocks, "same", loom=entry(*blocks, "follow", aliases=["stops"])),
        ],
        org={},
    )
    terms = ontology_plan_apply._candidates(plan)  # type: ignore[arg-type]
    assert (terms[invoice].spellings, terms[invoice].offered) == (("invoice", "bill"), True)
    assert terms[blocks].spellings[0] == "blocks" and not terms[blocks].offered
    assert {"blocked_by", "stops"} <= set(terms[blocks].spellings)


async def test_a_plan_row_reaches_as_the_register_dry_run_of_its_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an org plan reads a term's usage notes from the fields the plan changes,
    or counts a pending result as delivered: a row that edits only the description of a
    term with notes is still told to agents where it applies, and one whose result is
    pending is told nowhere."""
    from server.identity.app import ontology_plan_apply
    from server.identity.domain import ontology_reach
    from server.identity.domain.ontology_doc import TermEntry
    from server.identity.domain.ontology_plan import FieldChange, Planned

    def entry(name: str, status: Any, description: str) -> TermEntry:
        fields = {"description": description, "usage_notes": "Name the issuer."}
        return TermEntry("entity_type", name, "own", "", status, None, fields)

    def planned(name: str, status: Any) -> Planned:
        edit = FieldChange("description", None, "A bill.", "A bill sent.", "A bill sent.")
        return Planned(
            ("entity_type", name),
            "change",
            loom=entry(name, "accepted", "A bill."),
            result=entry(name, status, "A bill sent."),
            fields=(edit,),
        )

    plan = SimpleNamespace(rows=[planned("invoice", "accepted"), planned("receipt", "pending")])
    terms = ontology_plan_apply._candidates(plan)  # type: ignore[arg-type]
    answer = _plan_answer([_plan_row("invoice", "change"), _plan_row("receipt", "change")])

    async def reach(_org: str, candidates: list[Candidate], **_k: Any) -> Any:
        return ontology_reach.reach(candidates, [], ["billing", "ops"])

    async def readable(*_a: Any, **_k: Any) -> list[str]:
        return []

    monkeypatch.setattr(org_ontology, "org_reach", reach)
    monkeypatch.setattr(org_ontology, "_readable", readable)
    rows, reached = await org_ontology._plan_reach("acme", org_ontology._plan_answer(answer), terms)
    assert reached is not None and reached.delivered_in == 2
    lines = {r["name"]: r["reach_lines"] for r in rows}
    assert "Delivered to agents in 2 namespaces (has usage notes)." in lines["invoice"]
    assert not any(line.startswith("Delivered") for line in lines["receipt"])


async def test_a_reach_links_only_the_namespaces_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reach offers to open a namespace the org admin's token cannot read, or
    reads the caller's reach once per list."""
    from server.auth import authz
    from server.identity.domain import ontology_reach

    asked: list[list[str]] = []

    async def readable(_org: str, names: Any, *, unverified: str) -> list[str]:
        asked.append(sorted(names))
        return ["payments"]

    monkeypatch.setattr(authz, "readable_among", readable)
    reached = ontology_reach.Reach(
        namespaces=3,
        copied=ontology_reach.Sample(1, ("payments",)),
        hidden=ontology_reach.Sample(2, ("ops", "support")),
    )
    wire = await org_ontology.wire_reach("acme", reached)
    assert [(n.namespace, n.can_open) for n in wire.copied.names] == [("payments", True)]
    assert [(n.namespace, n.can_open) for n in wire.hidden.names] == [
        ("ops", False),
        ("support", False),
    ]
    assert asked == [["ops", "payments", "support"]]


# The fields each org op declares itself, beside the ones it copies from its namespace twin:
# its own, or a twin's field with the org's meaning.
_ORG_DECLARED = {
    "org.register_ontology": {"dry_run", "if_match_sha256", "code_refs", "entity"},
    "org.list_ontology": {"with_reach"},
    "org.set_inherited_ontology": {"action", "dry_run"},
}


@pytest.mark.parametrize("name", ORG_OPS)
def test_every_field_of_an_org_op_has_a_meaning_in_the_reference(name: str) -> None:
    """Fails when the generated reference leaves an org input or output field's meaning
    empty: the input copies its namespace twin's fields, whose meanings are the comments
    above them there (`fields_from`), each field only the org op takes has a description,
    and the output reads the comments of its namespace twin's output."""
    from scripts.codegen import docs_reference

    op = OPERATIONS_BY_NAME[name]
    rows = [
        *docs_reference._field_rows(op.input_model, True),
        *docs_reference._field_rows(op.output_model, False),
    ]
    assert [r for r in rows if r.endswith("|  |")] == []


@pytest.mark.parametrize("name", ORG_OPS)
def test_an_org_input_field_has_its_namespace_twin_s_http_schema(name: str) -> None:
    """Fails when the HTTP schema describes an org input field otherwise than its namespace
    twin's, or a field the org op declares itself carries no description."""
    mine = OPERATIONS_BY_NAME[name].input_model.model_json_schema()["properties"]
    twin = OPERATIONS_BY_NAME[name.replace("org.", "namespace.")].input_model
    theirs = twin.model_json_schema()["properties"]
    own = _ORG_DECLARED.get(name, set())
    assert {k: v for k, v in mine.items() if k not in own} == {
        k: theirs[k] for k in mine if k not in own
    }
    assert all(mine[k]["description"] for k in own)


@pytest.mark.parametrize(
    ("org", "twin", "field"),
    [
        (models.OrgRegisterOntologyInput, NamespaceRegisterOntologyInput, "if_match_sha256"),
        (models.OrgRegisterOntologyInput, NamespaceRegisterOntologyInput, "code_refs"),
        (models.OrgRegisterOntologyInput, NamespaceRegisterOntologyInput, "entity"),
        (models.OrgSetInheritedOntologyInput, NamespaceSetInheritedOntologyInput, "dry_run"),
    ],
)
def test_an_org_field_it_words_itself_keeps_its_twin_s_bounds(
    org: type[BaseModel], twin: type[BaseModel], field: str
) -> None:
    """Fails when a field an org input gives its own meaning (`described`) accepts another
    value or default than its namespace twin's."""
    mine = org.model_json_schema()["properties"][field]
    theirs = twin.model_json_schema()["properties"][field]
    assert {k: v for k, v in mine.items() if k != "description"} == {
        k: v for k, v in theirs.items() if k != "description"
    }


@pytest.mark.parametrize(
    "model", [models.OrgRegisterOntologyInput, models.OrgSetInheritedOntologyInput]
)
def test_an_org_dry_run_names_the_reach_it_answers(model: type[BaseModel]) -> None:
    """Fails when an org op's dry_run meaning leaves out the `reach` its dry run answers."""
    assert "reach" in model.model_fields["dry_run"].description


def test_the_org_register_s_precondition_names_the_org_s_list() -> None:
    """Fails when the org register's if_match_sha256 meaning names a namespace's list."""
    said = models.OrgRegisterOntologyInput.model_fields["if_match_sha256"].description
    assert "org.list_ontology" in said
    assert "the org sets nothing of" in said


@pytest.mark.parametrize("field", ["code_refs", "entity"])
def test_the_org_register_reference_says_it_refuses_a_namespace_field(field: str) -> None:
    """Fails when the org register's reference gives code_refs or entity a meaning an org
    admin could act on, where the handler refuses either with org_field_not_allowed."""
    from scripts.codegen import docs_reference

    rows = docs_reference._field_rows(models.OrgRegisterOntologyInput, True)
    [row] = [r for r in rows if r.startswith(f"| `{field}` |")]
    assert row.split(" | ")[-1].startswith("Refused (422 org_field_not_allowed)")


@pytest.mark.parametrize("name", ORG_OPS)
def test_no_org_field_meaning_speaks_of_the_namespace(name: str) -> None:
    """Fails when the org reference describes a field as acting on the namespace, as the
    meaning copied from a namespace op does, where the org op acts on the org, or names a
    vocabulary op without its plane (list_ontology), which reads as the namespace's op."""
    from scripts.codegen import docs_reference

    op = OPERATIONS_BY_NAME[name]
    rows = [
        *docs_reference._field_rows(op.input_model, True),
        *docs_reference._field_rows(op.output_model, False),
    ]
    assert [
        r
        for r in rows
        if re.search(r"\bthe namespace(?!s)\b", r, re.IGNORECASE)
        or re.search(r"(?<![\w.])[a-z_]+_ontology\b", r)
    ] == []


@pytest.mark.parametrize("name", ORG_OPS)
def test_no_org_field_meaning_is_a_type_checker_pragma(name: str) -> None:
    """Fails when an overridden field's `# type: ignore[...]` prints as its meaning."""
    from scripts.codegen import docs_reference

    op = OPERATIONS_BY_NAME[name]
    rows = [
        *docs_reference._field_rows(op.input_model, True),
        *docs_reference._field_rows(op.output_model, False),
    ]
    assert [r for r in rows if "type: ignore" in r] == []


def test_the_org_register_s_entry_is_never_said_to_be_null() -> None:
    """Fails when the org register's reference tells a client to expect a null entry: every
    build that serves org.register_ontology answers the entry it stores."""
    from scripts.codegen.docs_reference import _class_comments

    assert "null" not in _class_comments(models.OrgRegisterOntologyOutput)["entry"]


def test_the_org_list_says_which_namespace_fields_never_carry_data() -> None:
    """Fails when the org list's reference describes a field of a namespace's list that is
    always at its default at the org scope as if it carried data there."""
    from scripts.codegen.docs_reference import _class_comments

    said = _class_comments(models.OrgListOntologyOutput)
    for field in ("type_counts", "org_layer", "org_changes", "org_changes_total"):
        assert said[field].startswith("Always"), field
    assert "this namespace" not in said["delivery"] and "origin" not in said["delivery"]


@pytest.mark.parametrize("model", [models.OrgPlanOntologyOutput, models.OrgApplyOntologyOutput])
def test_the_org_plan_and_apply_say_when_their_fields_carry_no_data(model: type) -> None:
    """Fails when the org plan's or apply's reference describes first_types, null at the org
    scope, as if it carried data there, or leaves out that reach is null when no row
    changes a term (`org_ontology._plan_reach`)."""
    from scripts.codegen.docs_reference import _class_comments

    said = _class_comments(model)
    assert said["first_types"].startswith("Always null")
    assert said["reach"].endswith("null when no row changes a term.")


def _served(kind: str, name: str, **fields: Any) -> _OntologyEntry:
    at = datetime(2026, 1, 2)
    return _OntologyEntry(
        kind=kind, name=name, status="accepted", description="", created_by="", updated_at=at
    ).model_copy(update=fields)


async def test_the_list_reaches_the_terms_it_serves_as_it_serves_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `with_reach` builds a candidate from an org row rather than the entry the
    list serves: an org use of a seed relation stores no alias or inverse, yet a namespace
    term spelled as the seed's alias shadows it, as the term's set_inherited dry run counts.
    A row the list does not serve (vendor, as a `names` filter leaves one out) is not
    reached, and a seed relation the org sets nothing of has no reach."""
    seed = SEED_BY_NAME["references"]
    at = datetime(2026, 1, 2)
    rows = [
        {"kind": "relation_verb", "name": "references", "status": "accepted", "updated_at": at},
        {"kind": "entity_type", "name": "invoice", "status": "accepted", "updated_at": at},
        {"kind": "entity_type", "name": "vendor", "status": "accepted", "updated_at": at},
    ]
    served = NamespaceListOntologyOutput(
        org="acme-list-reach",
        namespace=ORG_LAYER,
        entries=[
            _served("entity_type", "invoice", aliases=["bill"]),
            _served(
                "relation_verb",
                "references",
                origin="seed",
                aliases=list(seed.aliases),
                inverse=seed.inverse,
            ),
            _served("relation_verb", "blocks", origin="seed", inverse="blocked_by"),
        ],
    )
    asked: list[list[Candidate]] = []

    async def listed(_input: Any) -> tuple[NamespaceListOntologyOutput, list[dict[str, Any]]]:
        return served, rows

    async def reach(_org: str, candidates: list[Candidate], **_k: Any) -> Any:
        asked.append(list(candidates))
        return ontology_reach.reach(candidates, [], ["billing"])

    async def readable(*_a: Any, **_k: Any) -> list[str]:
        return []

    monkeypatch.setattr(namespace_ontology, "list_ontology", listed)
    monkeypatch.setattr(org_ontology, "org_reach", reach)
    monkeypatch.setattr(org_ontology, "_readable", readable)
    sent = models.OrgListOntologyInput(org="acme-list-reach", with_reach=True)
    out = await org_ontology.handle_org_list_ontology(sent)
    [candidates] = asked
    assert {c.name: c.spellings for c in candidates} == {
        "invoice": ("invoice", "bill"),
        "references": ("references", "related_to", "referenced_by"),
    }
    entries = {e.name: e for e in out.entries}
    assert entries["invoice"].copied_in is not None and entries["blocks"].copied_in is None
    await org_ontology.handle_org_list_ontology(sent)
    assert len(asked) == 1  # the same candidates are served from the cache


async def test_a_list_of_no_org_term_reads_no_reach(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when `with_reach` reads the whole org's vocabulary, and can be refused for an
    unread directory, for a list that serves no term the org layer holds a row of: here
    `kind=relation_verb` over an org layer of entity types alone."""
    at = datetime(2026, 1, 2)
    rows = [{"kind": "entity_type", "name": "invoice", "status": "accepted", "updated_at": at}]
    served = NamespaceListOntologyOutput(
        org="acme-list-no-reach",
        namespace=ORG_LAYER,
        entries=[_served("relation_verb", "blocks", origin="seed", inverse="blocked_by")],
    )

    async def listed(_input: Any) -> tuple[NamespaceListOntologyOutput, list[dict[str, Any]]]:
        return served, rows

    async def reach(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no listed term to reach")

    monkeypatch.setattr(namespace_ontology, "list_ontology", listed)
    monkeypatch.setattr(org_ontology, "org_reach", reach)
    sent = models.OrgListOntologyInput(
        org="acme-list-no-reach", kind="relation_verb", with_reach=True
    )
    out = await org_ontology.handle_org_list_ontology(sent)
    assert out.shadow_checked
    assert [(e.name, e.copied_in, e.shadowed_in) for e in out.entries] == [("blocks", None, None)]
