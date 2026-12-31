"""Field projection on the point reads and their lists.

`memory.get`, `memory.bulk_get`, `memory.list`, `knowledge.get` and the other reads that
take `fields: [...]` name the output fields to keep. The handler resolves the names against
the fields the op serves once, before any read (`resolve_names`; an unknown name is a 422
with reason `unknown_field`, never a silent drop), stores the set on the response model's
private `_projection`, and the model's wrap serializer keeps only those keys plus the ones
every reader relies on (`found` / `unchanged`, the memory's `source_class`, the
`coverage`, and `resolved_from`, `next`, `searched`, `audience`, a labelled row's `label`
and what marks a private note when set, on a get row, and with a time field also
`verdict`, `withheld` and `since`; `memory_key`, `sensitivity`, `said_by`, `stage`,
`kind_state`, `instruction_refs`, `protected`, `expired`, `restore_refused`, the scope
fields, what marks a private note, a labelled row's `label`, the code state and a copied
row's `source_class` on a list entry, and on a list at another time also `verdict`,
`withheld`, `since` and `source_class`; the address, what says which answer it is, the
span, the class, a labelled document's `label` and `audience` on a document read). The
class is what the prompt fence reads to tell copied text (`prompt_fence.fence_untrusted`),
and so is the basis a decision's maker or owner keeps beside it wherever a projection
keeps them (`with_bases`). The `label` is what says a row or a document is hidden from
readers without the namespaces it names.
Unset, `_projection` is None and the payload is byte-identical to what every existing client
sees.
The search ops' `fields` names hit fields, which the transport projects once the receipts of
the whole hits are committed (`server.transport.reply_shaping`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from functools import cache
from types import MappingProxyType
from typing import Any, Final

from pydantic import BaseModel, SerializerFunctionWrapHandler, model_serializer

from server.core.errors import ValidationError

# The keys a projected payload always carries, per response model.
# `resolved_from` too: an answer given by another row (a followed redirect, a chunk id's
# parent) says so whatever the projection; it is absent on every other answer. `next` too:
# a miss that names how to read the key says so; it is absent on every other answer. So is
# `searched`, which says where a miss looked.
# `audience` too: the audience a content read was served for, absent when none was sent.
# `private`, `private_to` and `namespace` too: only a private note has them.
# `source_class` too, by which the prompt fence tells the text of a memory copied from
# outside Loom (`prompt_fence.fence_untrusted`), as `FETCH_ALWAYS` keeps a document's.
# `coverage` too: what the read covered, which says how far an answer that found nothing
# proves anything. So is `applied`, which says what the read served differently from how
# it was asked (the per-item rows it left out among it); absent when it says nothing.
# `label` too, which names the namespaces a labelled row is hidden from readers without
# (`labels.view_of`): a reader that narrows `fields` still tells such a row's text from
# text every reader of the namespace reads. It is absent on an unlabelled row. So is
# `access`, which names a decision only its item's list reads; absent on any other row.
GET_ALWAYS: frozenset[str] = frozenset(
    {
        "found",
        "access",
        "coverage",
        "applied",
        "unchanged",
        "resolved_from",
        "next",
        "searched",
        "audience",
        "private",
        "private_to",
        "namespace",
        "source_class",
        "label",
    }
)
# An answer for another time (`memory.get` and each `memory.bulk_get` entry) also keeps
# what says how to read it: the verdict, `withheld` (why a `value` answer has no text) and
# `since` (`deleted` on a served text whose key was deleted after it).
GET_AT_ALWAYS: frozenset[str] = GET_ALWAYS | {"verdict", "withheld", "since"}
# `sensitivity`, `said_by`, `stage`, `kind_state`, `protected`, `expired`,
# `restore_refused`, `instruction_refs`, the `fact_scope*` fields and the code state come
# with every list entry rather than by name: a reader that asked for one by name would get
# a 422 from a replica still on a build without the field.
# `said_by` and `stage` come together, so MCP's `lean` drops both on a decided row;
# `kind_state`, beside `stage`, stays left out of an entry of no kind.
# `source_class` comes with every entry too, so the prompt fence tells a copied memory's
# text whatever the projection.
# A labelled row's `label` comes with its entry for the reason `GET_ALWAYS` keeps it.
# A per-item decision's `access` comes with its entry too: a reader that narrows `fields`
# still tells a decision only its item's list reads.
LIST_ENTRY_ALWAYS: frozenset[str] = frozenset(
    {
        "memory_key",
        "access",
        "source_class",
        "label",
        "sensitivity",
        "said_by",
        "stage",
        "kind_state",
        "protected",
        "expired",
        "restore_refused",
        "instruction_refs",
        "fact_scope",
        "fact_branch",
        "fact_scope_label",
        "fact_scope_ended",
        "code_state",
        "changed_since",
        "private",
        "private_to",
    }
)


# What a `knowledge.get` answer, and each item of a read of several, keeps under `fields`:
# whether it was found or deferred, its address and the namespace it is read in; what says
# which answer it is (`replaced_by` for a renamed address, `your_draft` and `draft` for a
# document held as a draft, and `as_recorded`, `since` and `history_coverage` on a read at
# another time, whose answer alone carries them); what says which span of the text it
# holds and how the read continues (`cut` holds the one continuation); its
# `source_class`, by which the prompt fence tells the text of a document copied from
# outside Loom (`prompt_fence.fence_untrusted`), and the rest of the document's
# information-flow label (`audience_label`, `machine_authored`, `_meta`); a labelled
# document's `label`, for the reason `GET_ALWAYS` keeps a row's; with `fresh`, what the
# source read now; with `links`, the graph and what says how it was read (`applied`,
# `ignored_args`, `namespaces_unread_count`); and the audience the answer was served for
# (`AudienceEcho`), which an item does not carry, as it carries no links.
FETCH_ALWAYS: frozenset[str] = frozenset(
    {
        "found",
        "deferred",
        "source_uri",
        "namespace",
        "source_class",
        "audience_label",
        "machine_authored",
        "_meta",
        "label",
        "replaced_by",
        "your_draft",
        "draft",
        "as_recorded",
        "since",
        "history_coverage",
        "range",
        "complete",
        "evidence",
        "body_total",
        "truncated",
        "cut",
        "set_changed",
        "fresh",
        "fresh_unavailable",
        "graph",
        "applied",
        "ignored_args",
        "namespaces_unread_count",
        "audience",
    }
)


# A decision's maker and owner, each with the field beside it that says how it is known:
# the prompt fence tells a name a source gave by it (`prompt_fence.PEOPLE_BASIS_FIELDS`),
# so a projection that keeps the person keeps its basis, as it keeps `source_class`.
PERSON_BASES: Final[Mapping[str, str]] = MappingProxyType(
    {"decision_maker": "decision_maker_basis", "owner": "owner_basis"}
)


def with_bases(names: Collection[str]) -> frozenset[str]:
    """`names` with the basis of each decision person among them (`PERSON_BASES`)."""
    return frozenset(names).union(PERSON_BASES[n] for n in names if n in PERSON_BASES)


def resolve_names(
    known: Collection[str], fields: list[str] | None, *, always: frozenset[str] = frozenset()
) -> frozenset[str] | None:
    """The projection for `fields`: None when the caller asked for nothing (every field);
    otherwise the requested names, with the basis of a decision person among them
    (`with_bases`), plus `always`. Raises ValidationError (422, reason
    `unknown_field`, with the first unknown name in the order sent as `field`) on a name
    outside `known`, whose message names the unknown names, sorted, as plain words."""
    if not fields:
        return None
    asked = [str(f) for f in fields]
    if unknown := [f for f in asked if f not in known]:
        listed = sorted(set(unknown))
        raise ValidationError(
            f"fields: unknown field{'s' if len(listed) > 1 else ''} {', '.join(listed)}; "
            "known_fields lists the fields this op serves.",
            reason="unknown_field",
            field=unknown[0],
            unknown_fields=listed,
            known_fields=sorted(known),
        )
    return with_bases(asked) | always


@cache
def wire_names(model_cls: type[BaseModel]) -> frozenset[str]:
    """The names `model_cls` serves its fields under, which `fields` names: a field's alias
    where the model serializes by alias (`_meta` for `meta`), its attribute name otherwise."""
    by_alias = model_cls.model_config.get("serialize_by_alias", False)
    return frozenset(
        (info.serialization_alias or name) if by_alias else name
        for name, info in model_cls.model_fields.items()
    )


def resolve(
    model_cls: Any, fields: list[str] | None, *, always: frozenset[str]
) -> frozenset[str] | None:
    """`resolve_names` against the names `model_cls` serves (`wire_names`)."""
    return resolve_names(wire_names(model_cls), fields, always=always)


def project(data: dict[str, Any], keep: frozenset[str] | None) -> dict[str, Any]:
    """`data` with only the `keep` keys; `data` itself when keep is None."""
    if keep is None:
        return data
    return {k: v for k, v in data.items() if k in keep}


class ProjectedRow(BaseModel):
    """A list row that serializes only the fields a
    caller asked for. The handler resolves `fields` once with `resolve` and
    stamps the set on `_projection`; unset, the row is byte-identical to an
    unprojected one. Shared by the memory get/list rows and the knowledge
    list row."""

    _projection: frozenset[str] | None = None

    @model_serializer(mode="wrap")
    def _project(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return project(handler(self), self._projection)


def project_rows(
    rows: list[Any], model_cls: Any, fields: list[str] | None, *, always: frozenset[str]
) -> list[Any]:
    """Resolve `fields` once against `model_cls` and
    stamp the projection on every row (each a `ProjectedRow`). Unset fields
    leave the rows untouched — the page is byte-identical."""
    keep = resolve(model_cls, fields, always=always)
    if keep is not None:
        for r in rows:
            r._projection = keep
    return rows
