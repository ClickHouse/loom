"""The top-level names a call of an operation may carry.

These readers need the same answer: the transports name a key the op's model has no field
for (`server.transport.arg_check`), `skill.check` reports an example call that passes one
(`server.identity.app.skills`), the ledger keeps a call's arguments under the names its
op declares (`server.observability.event_args`), and `knowledge.composite.set` refuses a
part's request that holds such a key (`server.knowledge.app.composites`). The definition
lives here, below them, because an `app` module may not import the transport.
`PerItemInput` is the field every content read but a rendered block takes
(`server.operations.content.CENSUS`).
"""

from __future__ import annotations

from collections.abc import Iterator
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel, Field, GetJsonSchemaHandler
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from server.core.credential_fields import alias_keys
from server.core.per_item_scope import FIELD
from server.operations.base import MCP_HIDDEN

# Keys the transports read off the raw arguments themselves (consumer,
# traffic class, explain for the MCP lean shape, and the idempotency key MCP
# pops before validation). Never "ignored".
TRANSPORT_KEYS: frozenset[str] = frozenset(
    {"consumer", "traffic_class", "explain", "_idempotency_key", "idempotency_key"}
)
# The identity tuple (and the run a call joins). The SDKs and the dashboard client
# send it on every call whatever the op takes, so naming them on each answer
# would be noise, not a lost write.
IDENTITY_KEYS: frozenset[str] = frozenset(
    {"org", "namespace", "agent", "user_id", "session_id", "run_id"}
)


@lru_cache(maxsize=2048)
def known_fields(
    model: type[BaseModel], *, include_forbidden: bool = False
) -> frozenset[str] | None:
    """Every key `model` reads at the top level — field names and their
    aliases — or None when the model keeps extras itself (``extra='allow'``)
    or refuses them (``extra='forbid'``, unless ``include_forbidden`` is set),
    where nothing is silently lost."""
    extra = model.model_config.get("extra")
    if extra == "allow" or (extra == "forbid" and not include_forbidden):
        return None
    names: set[str] = set()
    for name, info in model.model_fields.items():
        names.add(name)
        names.update(alias_keys(info.alias))
        names.update(alias_keys(info.validation_alias))
    return frozenset(names)


def unread_keys(
    model: type[BaseModel], args: Any, *, skip: frozenset[str] = TRANSPORT_KEYS | IDENTITY_KEYS
) -> Iterator[str]:
    """The top-level keys of `args` that `model` would silently drop, in the call's order:
    those it has no field or alias for, less `skip`, by default the keys every call may
    carry (`TRANSPORT_KEYS`, `IDENTITY_KEYS`). No keys when the model keeps or refuses
    extras itself (`known_fields`)."""
    if not isinstance(args, dict) or not args:
        return
    known = known_fields(model)
    if known is None:
        return
    yield from (k for k in args if isinstance(k, str) and k not in known and k not in skip)


class PerItemInput(BaseModel):
    # Per-item content (a mirrored document, a row derived from one): false serves none,
    # "own" the rows you wrote, true all your access admits; unset, your own rows on a
    # bulk read, none on a recall read, all your access admits on any other. The document
    # searches of `knowledge.search`, `search.query` and `context.pack` count what they
    # leave out in `applied`.
    include_per_item: bool | Literal["own"] | None = Field(
        default=None, json_schema_extra=MCP_HIDDEN
    )

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        """The input's schema with the field after the op's own, where the SDKs list it:
        pydantic puts a base class's fields first."""
        schema = handler(core_schema)
        properties = handler.resolve_ref_schema(schema).get("properties", {})
        if FIELD in properties:
            properties[FIELD] = properties.pop(FIELD)
        return schema
