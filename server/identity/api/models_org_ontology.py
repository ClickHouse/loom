"""Wire models of the org's vocabulary ops (`org.register_ontology`, `org.list_ontology`,
`org.set_inherited_ontology`, `org.export_ontology`, `org.plan_ontology`,
`org.apply_ontology`): the terms every namespace of the org inherits, and where a change
of them reaches (docs/features/team-vocabulary.md#org-vocabulary).

Each input is its namespace op's without `namespace`, which the org layer's reserved
namespace takes; each output is its namespace op's, `namespace` naming that reserved
namespace."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, ClassVar, Literal, cast

from pydantic import BaseModel, Field, create_model

from server.identity.api.models_namespace_catalog import (
    NamespaceListOntologyInput,
    NamespaceListOntologyOutput,
    NamespaceRegisterOntologyInput,
    NamespaceRegisterOntologyOutput,
    OrgChange,
    VocabularyDelivery,
    _OntologyEntry,
)
from server.identity.api.models_ontology_files import (
    NamespaceApplyOntologyInput,
    NamespaceApplyOntologyOutput,
    NamespaceExportOntologyInput,
    NamespacePlanOntologyInput,
    NamespacePlanOntologyOutput,
    PlanRow,
)
from server.identity.api.models_ontology_inherited import (
    NamespaceSetInheritedOntologyInput,
    NamespaceSetInheritedOntologyOutput,
)
from server.operations.reply_shape import ReplyChars, ReplyResume


def _org_input(
    model: type[BaseModel],
    name: str,
    doc: str,
    drop: tuple[str, ...] = (),
    *,
    fitted: bool = False,
    described: Mapping[str, str] | None = None,
    **extra: Any,
) -> Any:
    """`model` without `namespace` and the fields `drop` names, plus `extra` (one that
    `model` declares replaces it in place), in the field order of `model`: an org op's
    input, which the org layer's reserved namespace completes into `model`
    (`org_ontology`). It keeps the bases of `model` that hold no `namespace` (the per-item
    and audience fields the transports read), whose fields it inherits rather than copies,
    so a census keyed by the declaring class (`content.field_key`) reads them as the shared
    ones; every field keeps its bounds. A read whose reply the transport fits (`fitted`)
    keeps the reply budget and the fields a cut reply continues by, as `model` takes them;
    any other op takes none, as its reply is not fitted. A field `described` names keeps its
    type, bounds and default from `model`, with the org's meaning given there. Like `model`
    it ignores a key it does not declare, so the `namespace` and `agent` every client sends
    with its identity are not refused. It names `model` as `fields_from`: the input has no
    class statement of the fields it copies, so the generated reference reads their
    meanings from the comments `model` holds."""
    budget: tuple[type[BaseModel], ...] = () if fitted else (ReplyChars,)
    held = [
        b
        for b in model.__mro__[1:]
        if issubclass(b, BaseModel)
        and b is not BaseModel
        and "namespace" not in b.model_fields
        and not issubclass(b, budget)
    ]
    bases = tuple(b for b in held if not any(o is not b and issubclass(o, b) for o in held))
    resume = () if fitted else ReplyResume.model_fields
    inherited = {n for b in bases for n in b.model_fields}
    fields: dict[str, Any] = {
        n: (f.annotation, f)
        for n, f in model.model_fields.items()
        if n != "namespace" and n not in drop and n not in resume and n not in inherited
    }
    for n, text in (described or {}).items():
        f = model.model_fields[n]
        # the assigned Field merges over the annotation's: only the description changes
        fields[n] = (Annotated[f.annotation, f], Field(description=text))
    fields.update(extra)  # a field `model` declares keeps its place
    source: Any = (ClassVar[type[BaseModel]], model)  # a class attribute, not a field
    return create_model(name, __base__=cast(Any, bases), __doc__=doc, fields_from=source, **fields)


OrgRegisterOntologyInput = _org_input(
    NamespaceRegisterOntologyInput,
    "OrgRegisterOntologyInput",
    """Register an org term every namespace of the org inherits, or change one (status
    `tombstoned` retires it everywhere it is followed); a namespace may follow, copy or hide
    it. Org admins only. The name and aliases are checked within the org layer and against
    the seed relations; a namespace term that shares a spelling keeps it there (shadowing),
    never refused. Code refs and an entity spec are refused: each namespace sets its own.
    dry_run checks the term as a save would and answers where it reaches (`reach`) without
    saving it.""",
    # above the org there is only the seed, which a build fixes
    drop=("if_match_inherited_sha256",),
    # code_refs and entity are kept rather than dropped: the input ignores a key it does not
    # declare, so a sent ref or spec would be lost unseen instead of refused
    described={
        "code_refs": "Refused (422 org_field_not_allowed) when it holds a ref: code refs "
        "resolve per namespace, so add them in each namespace that follows the term.",
        "entity": "Refused (422 org_field_not_allowed) when set: an entity spec ties records "
        "stored per namespace, so set it in each namespace that follows the term.",
        "if_match_sha256": "The sha256 org.list_ontology served for the term, or 'absent' for "
        "a term the org sets nothing of: refused (409) when it changed since; null checks "
        "nothing.",
    },
    dry_run=(
        bool,
        Field(
            default=False,
            description="Check the term as a save would and answer where it reaches (reach), "
            "without saving it.",
        ),
    ),
)

OrgListOntologyInput = _org_input(
    NamespaceListOntologyInput,
    "OrgListOntologyInput",
    """List the org's vocabulary: its own terms, which every namespace of the org
    inherits, and its use and hiding of the seed relations. Org admins only. with_reach also
    counts, on each term the org layer holds a row of, the namespaces that copy, hide or
    shadow it, reading the whole org's vocabulary.""",
    drop=("origin", "counts"),
    fitted=True,
    with_reach=(
        bool,
        Field(
            default=False,
            description="Also count, on each listed term the org layer holds a row of, the "
            "namespaces that copy, hide or shadow it; reads the whole org's vocabulary.",
        ),
    ),
)

# The org layer inherits from the seed alone, whose default is not used, so it holds no
# choice of its own for inherit_memory_facts to drop: Stop using gives that default back.
OrgInheritedAction = Literal[
    "follow", "hide", "show", "use_for_memory_facts", "stop_using_for_memory_facts"
]

OrgSetInheritedOntologyInput = _org_input(
    NamespaceSetInheritedOntologyInput,
    "OrgSetInheritedOntologyInput",
    """Follow, hide or show a seed relation for the whole org, or choose whether memory
    facts use it by default; a namespace that chose its own keeps it. Org admins only;
    dry_run previews and answers where the change reaches.""",
    drop=("if_match_inherited_sha256",),
    described={
        "dry_run": "Answer what the change would do and where it reaches (reach), and refuse "
        "as the change would, without saving it.",
    },
    action=(
        OrgInheritedAction,
        Field(
            # one line: the TypeScript SDK's JSDoc of the field is its first 160 characters
            description="follow drops the org's copy; hide and show turn the relation off and "
            "on across the org; the memory-facts actions set its use where a namespace chose none.",
        ),
    ),
)

OrgExportOntologyInput = _org_input(
    NamespaceExportOntologyInput,
    "OrgExportOntologyInput",
    """Export the org's vocabulary as a loom-ontology/1 YAML or JSON file. Org admins
    only.""",
    fitted=True,
)

OrgPlanOntologyInput = _org_input(
    NamespacePlanOntologyInput,
    "OrgPlanOntologyInput",
    """Preview what applying a loom-ontology/1 file to the org's vocabulary would change,
    term by term, with where each change reaches; nothing is written. Org admins only.""",
    fitted=True,
)

OrgApplyOntologyInput = _org_input(
    NamespaceApplyOntologyInput,
    "OrgApplyOntologyInput",
    """Apply a loom-ontology/1 file to the org's vocabulary, every namespace of the org
    inheriting the result; send the plan's expect to apply exactly what it previewed. Org
    admins only.""",
)


class NamespaceName(BaseModel):
    namespace: str
    # True when the caller may read the namespace, so its Structure page can be opened.
    can_open: bool = False


class NamespaceSample(BaseModel):
    # How many namespaces.
    total: int = 0
    # Up to 50 of them, by name.
    names: list[NamespaceName] = Field(default_factory=list)


class ShadowedSpelling(BaseModel):
    namespace: str
    # The term's spelling a term of that namespace holds, which resolves to that term
    # there.
    spelling: str


class LostParent(BaseModel):
    namespace: str
    # The parent type the change retires.
    parent_type: str
    # The namespace's entity types the change leaves without that parent type.
    types: list[str]


class Reach(BaseModel):
    # Namespaces of the org in the directory or holding vocabulary rows, but code and
    # deleted ones, which inherit nothing, and, for a change of entity types or attributes
    # alone, tracker and QA namespaces, which read relation verbs alone.
    namespaces: int = 0
    # Namespaces that keep their own copy of the term: the change does not reach them.
    copied: NamespaceSample = Field(default_factory=NamespaceSample)
    # Namespaces that hide the term.
    hidden: NamespaceSample = Field(default_factory=NamespaceSample)
    # An org Use or Stop using of a seed relation: namespaces that chose their own
    # memory-facts use, which the change does not reach.
    memory_facts_own: NamespaceSample = Field(default_factory=NamespaceSample)
    # An org Use or Stop using of a seed relation: namespaces whose memory facts follow it.
    memory_facts_in: int = 0
    # Spellings of the term a namespace term holds: they keep resolving to that term there.
    shadowed: list[ShadowedSpelling] = Field(default_factory=list)
    # False when the namespaces hold too many distinct spellings to check shadowing.
    shadow_checked: bool = True
    # A retire of entity types: per namespace and parent type, the types that lose it.
    loses_parent: list[LostParent] = Field(default_factory=list)
    # Namespaces whose agents are told the term (it has usage notes).
    delivered_in: int = 0
    # Namespaces whose extraction offers the entity type or the verb.
    offered_in: int = 0
    # Namespaces where it is the first entity type: extraction starts typing entities.
    first_type_in: int = 0
    # Namespaces it takes past the 20 accepted types extraction offers per input.
    over_offer_in: int = 0
    # The reach in words, one sentence each.
    lines: list[str] = Field(default_factory=list)


# A base of each org output that echoes `namespace`, so the reference words it for the org
# layer rather than as the namespace an op is sent.
class _OrgLayerEcho(BaseModel):
    # Always `_org`, the reserved namespace that holds the org layer's terms.
    namespace: str


class OrgRegisterOntologyOutput(_OrgLayerEcho, NamespaceRegisterOntologyOutput):
    # The entry as org.list_ontology now serves it, for a decision relation's name the org's
    # own row (listed with origin `org`).
    entry: _OntologyEntry | None = None
    # Digest of the entry now stored, as org.list_ontology serves it.
    sha256: str = "absent"
    # On a seed relation: whether the saved row follows the seed's relation fields or
    # keeps a copy of them; null on the org's own terms.
    layer_effect: Literal["follows", "copies"] | None = None
    # True when the save was only previewed (echoes the request): entry, sha256 and
    # layer_effect then answer what the save would store, and written is false.
    dry_run: bool = False
    # With dry_run, where the change reaches; null otherwise.
    reach: Reach | None = None


class OrgSetInheritedOntologyOutput(_OrgLayerEcho, NamespaceSetInheritedOntologyOutput):
    # The term as org.list_ontology serves it after the change (with dry_run, as it would).
    entry: _OntologyEntry
    # What the change does, in one sentence, with no count of stored facts, which are each
    # namespace's; with dry_run, reach says how many namespaces the change reaches.
    consequence: str
    # With dry_run, where the change reaches; null otherwise.
    reach: Reach | None = None


class OrgOntologyEntry(_OntologyEntry):
    # With with_reach, on a term the org layer holds a row of, the namespaces that copy,
    # hide or shadow it; null otherwise.
    copied_in: NamespaceSample | None = None
    hidden_in: NamespaceSample | None = None
    shadowed_in: NamespaceSample | None = None


class OrgListOntologyOutput(_OrgLayerEcho, NamespaceListOntologyOutput):
    # The matching terms, ordered by kind, then name.
    entries: list[OrgOntologyEntry]  # type: ignore[assignment]
    # Whether agents are told the org's terms, as in a namespace with no term of its own,
    # once per answer; null under a `kind` or a `status` other than accepted, which read
    # only some of them.
    delivery: VocabularyDelivery | None = None
    # Always null: the org list takes no `counts`.
    type_counts: dict[str, int] | None = None
    # Always false: the org layer inherits from the seed alone.
    org_layer: bool = False
    # Always empty, as the org layer inherits no org term.
    org_changes: list[OrgChange] = Field(default_factory=list)
    # Always 0, as org_changes is empty.
    org_changes_total: int = 0
    # With with_reach: false when the namespaces hold too many distinct spellings to check
    # shadowing.
    shadow_checked: bool = True


class OrgPlanRow(PlanRow):
    # Where the row's change reaches, in words.
    reach_lines: list[str] = Field(default_factory=list)


# A base of the org plan's and apply's outputs: the apply subclasses the namespace apply,
# not the org plan, so the field both word for the org layer lives here once.
class _OrgPlanFields(_OrgLayerEcho):
    # Always null: an org plan's reach says where a type is a namespace's first
    # (first_type_in).
    first_types: str | None = None


class OrgPlanOntologyOutput(_OrgPlanFields, NamespacePlanOntologyOutput):
    rows: list[OrgPlanRow]  # type: ignore[assignment]
    # Where the plan reaches, over every row; null when no row changes a term.
    reach: Reach | None = None


class OrgApplyOntologyOutput(_OrgPlanFields, NamespaceApplyOntologyOutput):
    rows: list[OrgPlanRow]  # type: ignore[assignment]
    # Where the apply reaches, over every row, read before it wrote; null when no row
    # changes a term.
    reach: Reach | None = None
