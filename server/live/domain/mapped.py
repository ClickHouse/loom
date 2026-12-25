"""Mapped live operations: a spec's operations that the source worker runs against an
upstream from a live profile.

A mapped spec is `{"live_ops": [...]}`, the same objects the live profile writes. Loom
reads of each what its call surface needs (`MappedOpView`): the name, the kind, the
credential mode, the parameter schema, the columns and their item roles, the golden
parameters and the cache time. The rest, the call itself above all, is the worker's to
validate and run. Each operation is stored in the spec's canonical form with its object
as written (`operation_form`), so the digest an approval pins and the digest the worker
checks are computed over the same bytes; that digest and the item roles are read once per
definition (`body_of`). No I/O.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from server.live.domain.model import DIGEST_PATTERN, CredentialMode, LiveItem, Operation, OpKind

_Digest = Annotated[str, StringConstraints(pattern=DIGEST_PATTERN)]
_Name = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]

# The most canonical JSON (`canonical`) one mapped spec holds: Loom's own bound on a whole
# spec, where the worker bounds each operation alone.
# not a setting: a fixed bound on what one approval pins
MAX_SPEC_BYTES: Final = 65_536
# The operations one mapped spec holds, as a live profile does.
# not a setting: the worker's own bound on the same objects
MAX_LIVE_OPS: Final = 32

# The type a declared column answers, as a live result's columns name it.
_COLUMN_TYPE: Final[Mapping[str, str]] = {
    "string": "String",
    "integer": "Int64",
    "number": "Float64",
    "boolean": "Bool",
    "datetime": "String",
    "json": "String",
}
# The keys of a parameter schema and of each of its properties, by type: the worker's
# subset, which holds nothing that evaluates.
_SCHEMA_KEYS: Final = frozenset({"type", "properties", "required", "additionalProperties"})
_PROPERTY_KEYS: Final[Mapping[str, frozenset[str]]] = {
    "string": frozenset({"type", "description", "maxLength", "enum"}),
    "integer": frozenset({"type", "description", "minimum", "maximum"}),
    "number": frozenset({"type", "description", "minimum", "maximum"}),
    "boolean": frozenset({"type", "description"}),
}
_PARAM_TYPE: Final[Mapping[str, str]] = {"integer": "int", "number": "float"}
# The object's key each field of the stored definition is read from (`operation_form`),
# and a parameter's schema keyword by its field: what a refusal of the definition names.
_OBJECT_KEYS: Final[Mapping[str, str]] = {"id": "name", "title": "name", "golden_params": "golden"}
_SCHEMA_KEYWORDS: Final[Mapping[str, str]] = {
    "max_length": "maxLength",
    "min": "minimum",
    "max": "maximum",
    "values": "enum",
}


class MappedOptions(BaseModel):
    """A mapped registration's options (`live_sources.engine_json`): the worker that runs
    its operations, the live profile it runs them from, the account profile a person's
    operation reads through, and the placement values whose rows it may return."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    worker_id: UUID
    profile_digest: _Digest
    account_profile_digest: _Digest | None = None
    placement_values: Annotated[
        list[Annotated[str, StringConstraints(min_length=1, max_length=256)]],
        Field(max_length=256),
    ] = []


class MappedColumn(BaseModel):
    """A column of an operation's rows; its `path` is the worker's."""

    model_config = ConfigDict(extra="allow", frozen=True)

    name: _Name
    type: Literal["string", "integer", "number", "boolean", "datetime", "json"] = "string"


class MappedItemRoles(BaseModel):
    """The columns that make a row an item."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    title: str
    url: str | None = None
    status: str | None = None
    updated_at: str | None = None
    placement: str | None = None


class MappedOpView(BaseModel):
    """What Loom reads of one live operation; the worker validates the rest."""

    model_config = ConfigDict(extra="allow", frozen=True)

    name: _Name
    description: Annotated[str, StringConstraints(min_length=1, max_length=300)]
    kind: OpKind = "query"
    credential_mode: CredentialMode = "service"
    call: dict[str, Any]
    parameters: dict[str, Any]
    columns: Annotated[list[MappedColumn], Field(max_length=64)] = []
    item: MappedItemRoles | None = None
    golden: dict[str, Any]
    cache_ttl_s: int = Field(default=0, ge=0, le=3600)


class Unmapped(ValueError):
    """A parameter schema Loom cannot declare: `parameter` names the property, or is ""
    for the schema itself."""

    def __init__(self, parameter: str) -> None:
        super().__init__(parameter)
        self.parameter = parameter


def op_sha256(raw_op: Mapping[str, Any]) -> str:
    """The digest a mapped operation is approved by: the SHA-256 of its object as the
    spec writes it, in canonical JSON (sorted keys, no spaces, UTF-8, no NaN), with no
    default filled in. The source worker computes the same over the same object in its
    live profile, so an operation either side reads another way refuses.

    It hashes an operation's definition, where `digests.op_digest` names one call of it
    by its parameters. It does not use the JSON of `digests`, which writes a value JSON
    cannot hold as its text and writes NaN: the worker's spelling refuses both."""
    return hashlib.sha256(canonical(raw_op).encode()).hexdigest()


def canonical(value: Any) -> str:
    """`value` as the worker spells it: sorted keys, no spaces, UTF-8 text as it is.
    Raises `ValueError` for a number JSON cannot hold (NaN, an infinity)."""
    return json.dumps(
        value, allow_nan=False, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def sends_post(raw_op: Mapping[str, Any]) -> bool:
    """Whether the operation's call is an HTTP POST, which only an admin's attestation
    that it reads lets an approval pin."""
    call = raw_op.get("call")
    return isinstance(call, Mapping) and call.get("method") == "POST"


def _param_form(name: str, prop: Any, required: bool) -> dict[str, Any]:
    kind = prop.get("type") if isinstance(prop, dict) else None
    if not isinstance(kind, str) or not prop.keys() <= _PROPERTY_KEYS.get(kind, frozenset()):
        raise Unmapped(name)
    form: dict[str, Any] = {"name": name, "required": required}
    if kind == "string":
        values = prop.get("enum")
        if values is not None:
            form |= {"type": "enum", "values": values}
        else:
            form |= {"type": "string", "max_length": prop.get("maxLength")}
    elif kind == "boolean":
        form["type"] = "bool"
    else:
        form |= {"type": _PARAM_TYPE[kind], "min": prop.get("minimum"), "max": prop.get("maximum")}
    if (description := prop.get("description")) is not None:
        form["description"] = description
    return form


def params_of(schema: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The parameters a schema of the worker's subset declares, in the spec's parameter
    form: a string (`maxLength`), a string `enum`, an integer or number (`minimum`,
    `maximum`) and a boolean, `required` setting required. Raises `Unmapped` for any other
    keyword (`pattern`, `$ref`), type (a nested object) or schema shape."""
    properties, required = schema.get("properties"), schema.get("required", [])
    if (
        not schema.keys() <= _SCHEMA_KEYS
        or schema.get("type") != "object"
        or not isinstance(properties, dict)
        or not isinstance(required, list)
    ):
        raise Unmapped("")
    return [_param_form(name, prop, name in required) for name, prop in properties.items()]


def operation_form(raw_op: Mapping[str, Any]) -> dict[str, Any]:
    """The stored definition of a mapped operation in the spec's canonical shape
    (`LiveOperationIn`), with its object as written in `live_op`. Raises pydantic's
    `ValidationError` for an object Loom cannot read and `Unmapped` for its parameters."""
    view = MappedOpView.model_validate(raw_op)
    return {
        "id": view.name,
        "kind": view.kind,
        "title": view.name.replace("_", " "),
        "description": view.description,
        "params": params_of(view.parameters),
        # An operation that declares no column answers each result element's JSON in one.
        "columns": [{"name": c.name, "type": _COLUMN_TYPE[c.type]} for c in view.columns]
        or [{"name": "value", "type": "String"}],
        "golden_params": view.golden,
        "cache_ttl_s": float(view.cache_ttl_s) or None,
        "credential_mode": view.credential_mode,
        "live_op": dict(raw_op),
    }


def object_loc(loc: Sequence[int | str], form: Mapping[str, Any]) -> tuple[int | str, ...]:
    """Where in the operation's object the field of its stored definition `form`
    (`operation_form`'s) at `loc` was read from: a parameter's under
    `parameters.properties.<name>`, the golden parameters under `golden`."""
    match tuple(loc):
        case ("params",):  # too many parameters
            return ("parameters", "properties")
        case ("params", int(at), *field):
            name = form["params"][at]["name"]
            if not field or field[0] == "name":
                return ("parameters", "properties", name)
            keyword, *rest = field
            return (
                "parameters",
                "properties",
                name,
                _SCHEMA_KEYWORDS.get(str(keyword), keyword),
                *rest,
            )
        case (head, *rest):
            return (_OBJECT_KEYS.get(str(head), head), *rest)
    return ()


def body_of(raw_op: Mapping[str, Any]) -> dict[str, Any]:
    """A mapped operation's body: its object as written (`live_op`), with the digest the
    worker checks it by (`sha256`) and its item roles (`item`), read once per definition
    rather than on every call. Raises pydantic's `ValidationError` for item roles of
    another shape."""
    item = raw_op.get("item")
    return {
        "live_op": raw_op,
        "sha256": op_sha256(raw_op),
        "item": MappedItemRoles.model_validate(item) if item is not None else None,
    }


def item_roles(op: Operation) -> MappedItemRoles | None:
    """The item roles a mapped operation declares; None for one that answers rows only."""
    roles = op.body.get("item")
    return roles if isinstance(roles, MappedItemRoles) else None


def place(
    rows: Sequence[Sequence[Any]], placement_index: int | None, allowed: frozenset[str]
) -> tuple[list[Sequence[Any]], int]:
    """The rows whose placement value is in `allowed`, and how many were dropped. With no
    placement column, the registration places every row. With one and an empty
    `allowed`, every row is dropped: a placement nobody declared places nothing."""
    if placement_index is None:
        return list(rows), 0
    kept = [r for r in rows if isinstance(v := r[placement_index], str) and v in allowed]
    return kept, len(rows) - len(kept)


def _text(value: Any) -> str:
    """A role column's value as text: '' for none, any other non-string as JSON."""
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value)


def items_of(
    columns: Sequence[tuple[str, str]],
    rows: Sequence[Sequence[Any]],
    roles: MappedItemRoles,
    locator: Callable[[str], str],
) -> tuple[LiveItem, ...]:
    """The rows as items: their id and title from the role columns, their link from the
    `url` role when it holds text; `locator` names each by its id. A row whose id is
    empty is no item."""
    at = {name: i for i, (name, _) in enumerate(columns)}
    id_at, title_at = at[roles.id], at[roles.title]
    url_at = at.get(roles.url) if roles.url is not None else None
    items: list[LiveItem] = []
    for row in rows:
        item_id = _text(row[id_at])
        if not item_id:
            continue
        url = row[url_at] if url_at is not None else None
        items.append(
            LiveItem(
                id=item_id,
                title=_text(row[title_at]),
                url=url if isinstance(url, str) and url else None,
                kind="mapped",
                locator=locator(item_id),
            )
        )
    return tuple(items)
