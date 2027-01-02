"""One namespace whose record schema `finding` declares a link, for the unit tests of agent
findings: its relations, its records in a recording ClickHouse fake, the finding lease and
the in-memory link store of test_item_links_write.

`install` patches them in. A record read answers the newest active record the fake's
inserts hold in the key's own namespace, unless the request's label scope hides it (its id
is in `hidden`) and the read is not a write's, and each record read and live links read
records whether it ran with sequential consistency and as a decision statement.
`answer_heads` replaces what a record read answers (a replica that has not received a
write). The lease is free unless its name is in `busy`; `on_take` runs as a waiting holder
takes it, as the other writer finishing first.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest

from server.core import ch, naming
from server.identity.domain import relations
from server.identity.domain.relations import AttributeDef, RelationDef
from server.knowledge.app import document_rules, findings, item_links_write
from server.knowledge.domain.findings import finding_address
from server.memory.api.models_records import MemoryRecordWriteInput, RecordFieldInput
from server.memory.app import records
from server.memory.app.records import RecordHead
from server.memory.store import records as records_store
from server.memory.store.records import ActiveRecord
from tests.unit.ch_fake import RecordingCH, Statement
from tests.unit.test_item_links_write import Store

ORG, NS, SCHEMA = "acme", "eng", "finding"
SCHEMA_ID = "00000000-0000-0000-0000-0000000000f1"
ISSUE_2, ISSUE_3 = "issue://example/app/2", "issue://example/app/3"
AGENT = "process:bot"
PERSON = "human:ana@example.com"
# A schema's name and how a refusal writes it (`quoted_name`): an ordinary one, one that
# holds a quote mark, and one whose quoted form is past the bound on a listed name. The
# last is made of quote marks: a name of plain characters past that bound makes an address
# over the address bound, which a record write refuses first.
SCHEMA_NAMES = [
    pytest.param(SCHEMA, "'finding'", id="ordinary"),
    pytest.param("on-call's", r"'on-call\x27s'", id="quote"),
    pytest.param("'" * 512, "(name not shown)", id="past-the-bound"),
]
LINK_JSON = '{"address_field":"item","relation":"suspected_cause","title_field":"summary"}'
FIELD_DEFS = [
    {"field_name": "item", "field_type": "string", "required": True, "identity": True},
    {"field_name": "summary", "field_type": "string", "required": True, "identity": False},
]
IX = relations.index(
    [
        RelationDef("suspected_cause", from_types=("item",), to_types=("item:record",)),
        RelationDef("hints", authority_class="lead", to_types=("item:record",)),
        RelationDef("old_cause", status="tombstoned"),
        RelationDef(
            "graded_cause",
            to_types=("item:record",),
            attributes=(AttributeDef("severity", "keyword", required=True),),
        ),
    ]
)
# The registry once the namespace has retired the finding's relation.
RETIRED = relations.index(
    [
        RelationDef(
            "suspected_cause",
            from_types=("item",),
            to_types=("item:record",),
            status="tombstoned",
        )
    ]
)


def record(
    item: object = ISSUE_2,
    *,
    key: str = "",
    summary: str = "The retry loop drops a page.",
    schema: str = SCHEMA,
) -> MemoryRecordWriteInput:
    """A finding's record write by the agent to the schema `schema`, keyed by `key` or by
    its item."""
    fields = {"summary": RecordFieldInput(value=summary)}
    if item is not None:
        fields["item"] = RecordFieldInput(value=item)  # type: ignore[arg-type]
    return MemoryRecordWriteInput(
        org=ORG,
        namespace=NS,
        schema_name=schema,
        memory_key=key,
        fields=fields,
        agent="bot",
        user_id="bo@example.com",
        session_id="s1",
    )


@dataclass
class Read:
    """One head or live links read: its keys and the scopes it ran in."""

    what: str
    sequential: bool
    decision: bool


@dataclass
class World:
    """The namespace's stores and its caller: `actor` writes over `transport`."""

    actor: str = AGENT
    transport: str = "http"
    ch: RecordingCH = field(default_factory=lambda: RecordingCH(strict=False))
    links: Store = field(default_factory=Store)
    link_json: str = LINK_JSON
    # the name of the namespace's schema
    schema: str = SCHEMA
    # the schema's status; None: the namespace holds no such schema
    schema_status: str | None = "active"
    open: bool = True
    busy: set[str] = field(default_factory=set)
    taken: list[str] = field(default_factory=list)
    on_take: list[Callable[[], Any]] = field(default_factory=list)
    superseded: set[str] = field(default_factory=set)
    # the record ids the request's label scope leaves out
    hidden: set[str] = field(default_factory=set)
    reads: list[Read] = field(default_factory=list)
    answer_heads: Callable[[Collection[tuple[str, str, str]]], dict[Any, RecordHead]] | None = None

    # --- the records ------------------------------------------------------------------

    def active(self, key: tuple[str, str, str]) -> list[dict[str, Any]]:
        """The key's active records, oldest first."""
        return [
            r
            for r in self.ch.inserted("loom.memory_records")
            if (r["namespace"], r["schema_name"], r["memory_key"]) == key
            and r["record_id"] not in self.superseded
        ]

    def head(self, key: tuple[str, str, str], *, for_write: bool = False) -> RecordHead | None:
        """The key's newest active record in its own namespace that the request may read,
        or whatever it may read with `for_write`."""
        rows = [r for r in self.active(key) if for_write or r["record_id"] not in self.hidden]
        if not rows:
            return None
        r = rows[-1]
        return RecordHead(
            *key,
            r["record_id"],
            r["identity_agent"],
            r["user_id"],
            r["session_id"],
            r["record_json"],
            source_class=r.get("source_class", ""),
            reach_removed=tuple(r.get("reach_removed") or ()),
        )

    def put_head(self, key: tuple[str, str, str], item: str, *, record_id: str) -> None:
        """A record of `key` naming `item`, written by another call, under the name `key`
        holds: a derived shadow's included."""
        self.ch.calls.append(
            _insert(
                {
                    "record_id": record_id,
                    "namespace": key[0],
                    "schema_name": key[1],
                    "memory_key": key[2],
                    "identity_agent": "bot",
                    "user_id": "bo@example.com",
                    "session_id": "s1",
                    "record_json": json.dumps({"item": item, "summary": "Moved."}),
                    "created_at": datetime(2026, 1, 2),
                }
            )
        )

    def owner(self, memory_key: str) -> str:
        return finding_address(NS, self.schema, memory_key)

    def live(self, owner: str) -> list[tuple[str, str, str, str, str]]:
        """The live link rows of `owner`: (asserter, relation, from, basis, authority)."""
        return sorted(
            (r["asserter"], r["relation"], r["from_address"], r["basis"], r["authority"])
            for r in self.links.newest_links().values()
            if r["owner_uri"] == owner and not r["removed"]
        )

    # --- the patched calls ------------------------------------------------------------

    async def _active_schema(
        self, org: str, namespace: str, name: str
    ) -> tuple[str, list[dict[str, Any]], dict[str, dict[str, Any]], str]:
        return SCHEMA_ID, FIELD_DEFS, {f["field_name"]: f for f in FIELD_DEFS}, self.link_json

    async def _schema_row(self, org: str, namespace: str, name: str) -> dict[str, Any] | None:
        if (namespace, name) != (NS, self.schema) or self.schema_status is None:
            return None
        return {
            "schema_id": SCHEMA_ID,
            "name": self.schema,
            "status": self.schema_status,
            "link_json": self.link_json,
        }

    async def _active_records(
        self, org: str, namespace: str, schema: str, key: str, **_: Any
    ) -> list[ActiveRecord]:
        """The key's newest active record under the target and under its derived shadow."""
        found = []
        for name in naming.key_names(namespace):
            if rows := self.active((name, schema, key)):
                r = rows[-1]
                found.append(
                    ActiveRecord(
                        r["record_id"],
                        r.get("memory_id"),
                        r["record_json"],
                        r["created_at"],
                        namespace=name,
                        source_class=r.get("source_class", ""),
                        writer=(r["identity_agent"], r["user_id"], r["session_id"]),
                    )
                )
        return found

    async def _supersede(self, org: str, namespace: str, schema: str, key: str, **_: Any) -> None:
        self.superseded |= {r["record_id"] for r in self.active((namespace, schema, key))}

    async def _target_records(
        self, org: str, refs: Collection[tuple[str, str, str]], *, for_write: bool = False
    ) -> dict[tuple[str, str, str], RecordHead]:
        self.reads.append(Read("heads", ch.sequential_reads_active(), ch.decision_reads_var.get()))
        if self.answer_heads is not None:
            return self.answer_heads(refs)
        return {k: h for k in refs if (h := self.head(k, for_write=for_write)) is not None}

    async def _relations(self, org: str, namespace: str) -> relations.RelationIndex:
        return IX

    async def _links_open(self) -> bool:
        return self.open

    @asynccontextmanager
    async def _holding(self, name: str, **_: Any) -> AsyncIterator[bool]:
        self.taken.append(name)
        if name in self.busy:
            yield False
            return
        while self.on_take:
            await _maybe(self.on_take.pop(0)())
        yield True

    def install(self, monkeypatch: pytest.MonkeyPatch) -> World:
        self.ch.install(monkeypatch, "server.memory.app.records")
        self.links.install(monkeypatch)
        live_owned = findings.links_store.live_owned

        async def watched(org: str, namespace: str, owners: Sequence[str], **kw: Any) -> Any:
            self.reads.append(
                Read("links", ch.sequential_reads_active(), ch.decision_reads_var.get())
            )
            return await live_owned(org, namespace, owners, **kw)

        monkeypatch.setattr(findings.links_store, "live_owned", watched)
        monkeypatch.setattr(records, "_active_schema", self._active_schema)
        monkeypatch.setattr(records_store, "active_records_of_key", self._active_records)
        monkeypatch.setattr(records, "supersede_active_record", self._supersede)
        monkeypatch.setattr(records, "target_records", self._target_records)
        monkeypatch.setattr(records, "schema_row", self._schema_row)
        monkeypatch.setattr(findings, "load_relations", self._relations)
        monkeypatch.setattr(item_links_write, "load_relations", self._relations)
        monkeypatch.setattr(item_links_write, "links_open", self._links_open)
        monkeypatch.setattr(findings.leases, "holding", self._holding)
        monkeypatch.setattr(findings, "writer_actor", lambda fallback="": self.actor)
        monkeypatch.setattr(document_rules, "review_actor", lambda: self.actor)
        monkeypatch.setattr(document_rules.invocation, "call_transport", lambda: self.transport)
        return self


def _insert(row: dict[str, Any]) -> Statement:
    return Statement("insert", "", {}, table="loom.memory_records", rows=(dict(row),))


async def _maybe(value: Any) -> None:
    if hasattr(value, "__await__"):
        await value
