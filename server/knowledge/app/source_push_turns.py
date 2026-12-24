"""The push contract and the owner fields of table and push sources.

A push source is a source assigned to a worker subject whose documents the owner's own
service sends on the worker turn protocol (`PushSession` in the SDKs): claim, stored,
put_batch and commit, as a worker sends a table's rows. It is assigned with reader
`push`, `PUSH_PROFILE_DIGEST`, selection `listed` and the one item `*`; the worker
subject is the owner's service account. Nobody but the owner lists it, so its turn is
full only when the owner asked for a full one (`knowledge.source.sync_now` with `full`),
and a full turn's commit with `listing: complete` retires the copies the turn did not
name, under the deployment's share guard. An incremental turn retires nothing.

A claim may name the one source it asks for (`name` and `namespace`): the owner's
service claims the source it pushes, and no other source assigned to the same subject.

A table or push source may name an owner webhook, a webhook of its namespace that takes
`source.erasure_notice`, and say its documents are `derived`: produced from Loom reads,
so every entry it stores declares what it came from. Both live on the source's card,
never in the registry row, which every registry write rewrites whole, and are set by
knowledge.source.worker_assign once every live process runs `OWNER_WEBHOOK_MIGRATION`.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final, Protocol

from server.auth import machines
from server.core import ch
from server.core.ch import sequential_reads
from server.core.errors import BadConfigError, ValidationError
from server.knowledge.api.models_sources import KnowledgeSourceWorkerAssignInput
from server.knowledge.domain.assigned_source import (
    OWNER_READERS,
    OWNER_WEBHOOK_MIGRATION,
    PUSH_PROFILE_DIGEST,
    PUSH_READER,
    AssignedSourceConfig,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import catalog as catalog_store
from server.memory.app import webhooks
from server.memory.domain.webhook_events import ERASURE_NOTICE

# The one item of a push source: its whole set, which only the owner lists.
PUSH_ITEMS: Final = ("*",)
# The card columns an assignment sets, by their wire fields.
OWNER_FIELDS: Final = ("owner_webhook", "derived")


def validate_push_registration(input: KnowledgeSourceWorkerAssignInput) -> None:
    """A `push` assignment holds `PUSH_PROFILE_DIGEST`, selection `listed` and the one
    item `*`; BAD_CONFIG names each field that does not, never its value."""
    bad = [
        field
        for field, ok in (
            ("profile_digest", input.profile_digest == PUSH_PROFILE_DIGEST),
            ("selection", input.selection == "listed"),
            ("items", tuple(i.id for i in input.items) == PUSH_ITEMS),
        )
        if not ok
    ]
    if bad:
        raise BadConfigError(
            f"a push source is assigned with profile_digest {PUSH_PROFILE_DIGEST}, selection "
            f"listed and the one item *: check {', '.join(bad)}"
        )


async def require_owner_webhook(org: str, namespace: str, webhook_id: str) -> None:
    """'' passes. Any other id names a live webhook of the namespace that takes
    `source.erasure_notice`, or the call is refused 422 naming the field."""
    if webhook_id and not await webhooks.takes(org, namespace, webhook_id, ERASURE_NOTICE):
        raise ValidationError(
            f"owner_webhook: no webhook of this namespace with that id takes "
            f"{ERASURE_NOTICE}; register one with webhook.register (events: "
            f"[{ERASURE_NOTICE}]) and send its webhook_id",
            field="owner_webhook",
            reason="owner_webhook_unknown",
        )


async def card_fields(input: KnowledgeSourceWorkerAssignInput) -> dict[str, Any]:
    """The card columns the assignment sets, by name: each owner field a table or push
    source's assignment sends; {} for any other reader's. A value other than '' or false
    is taken only by a table or push source (BAD_CONFIG naming the field), only once every
    live process runs `OWNER_WEBHOOK_MIGRATION` (503 OVERLOADED `rollout_incomplete`), and
    an owner webhook only when it takes the notice (`require_owner_webhook`)."""
    sent = {f: v for f in OWNER_FIELDS if (v := getattr(input, f)) is not None}
    if input.reader not in OWNER_READERS:
        if named := [f for f, v in sent.items() if v]:
            raise BadConfigError(
                f"{', '.join(named)}: only a source of the reader "
                f"{' or '.join(OWNER_READERS)} takes it"
            )
        return {}  # its card holds neither
    if any(sent.values()):
        await machines.require_fleet(ch.get_client(), OWNER_WEBHOOK_MIGRATION)
        await require_owner_webhook(input.org, input.namespace, sent.get("owner_webhook") or "")
    return sent


class _Offered(Protocol):
    @property
    def namespace(self) -> str: ...

    @property
    def name(self) -> str: ...


def named_offer[O: _Offered](offers: Sequence[O], namespace: str, name: str) -> list[O]:
    """The offers a claim weighs: every one, or with `name` the one source of that name in
    `namespace`, so an owner's service claims the source it pushes and no other."""
    if not name:
        return list(offers)
    return [o for o in offers if (o.namespace, o.name) == (namespace, name)]


def periodic(config: AssignedSourceConfig) -> bool:
    """Whether the source's turns are full by age as well as on request: every reader's
    but a push source's, which only its owner lists, so a turn the schedule made full
    would read an incremental push as a whole listing."""
    return config.reader != PUSH_READER


async def source_derived(src: KnowledgeSource, config: AssignedSourceConfig) -> bool:
    """Whether the source's card says its documents are produced from Loom reads: one
    read, made only for a reader that takes the flag (`OWNER_READERS`)."""
    if config.reader not in OWNER_READERS:
        return False
    with sequential_reads():  # a flag set on another replica a moment ago holds
        return await catalog_store.card_derived(src.org, src.namespace, src.name, src.source_id)


__all__ = [
    "OWNER_FIELDS",
    "PUSH_ITEMS",
    "card_fields",
    "named_offer",
    "periodic",
    "require_owner_webhook",
    "source_derived",
    "validate_push_registration",
]
