"""No plain contact identifier reaches an entity table or a link row a record owns: the
record table holds its declared columns only, none named for a contact; the shared entity
fixtures hold a contact only where a writer's input takes one (`match_values`); and the
seed written through `put_records` sends no statement, row or log line that holds one."""

from __future__ import annotations

import contextlib
import json
import logging
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from server.auth import machines
from server.core import keyed_hash, leases
from server.core.keyed_hash import CONTACT_RE, contains_contact
from server.knowledge.app import item_links_write
from server.memory.app import entity_records as app
from server.memory.domain import entity_kinds as ek
from server.memory.domain.provenance import cli_actor
from tests.unit.ch_fake import RecordingCH
from tests.unit.schema_ddl import column_names

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
KINDS = json.loads((FIXTURES / "entity_kinds.json").read_text())
SEED = json.loads((FIXTURES / "entity_records_seed.json").read_text())
# Every column of loom.entity_records: a new one is added here on purpose, never by a
# migration alone.
RECORD_COLUMNS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "actor",
    "source_class",
    "kind",
    "key",
    "origin",
    "partition",
    "names",
    "name_keys",
    "aliases",
    "match_keys",
    "person_keys",
    "attributes",
    "state",
    "retired_at",
    "first_seen",
    "last_seen",
    "digest",
    "version",
)
CONTACT_NAMED = re.compile(r"e?mail|phone|contact", re.IGNORECASE)


def test_the_record_table_holds_its_declared_columns_and_none_named_for_a_contact() -> None:
    assert tuple(column_names("entity_records")) == RECORD_COLUMNS
    assert [c for c in RECORD_COLUMNS if CONTACT_NAMED.search(c)] == []


def _values(node: Any, under: str = "") -> Iterator[tuple[str, str]]:
    """Every string in `node` with the top-level input key it sits under."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _values(v, under or k)
            yield under or k, k
    elif isinstance(node, list):
        for v in node:
            yield from _values(v, under)
    elif isinstance(node, str):
        yield under, node


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("entity_*.json")), ids=lambda p: p.name)
def test_a_fixture_holds_a_contact_only_as_a_match_value(path: Path) -> None:
    doc = json.loads(path.read_text())
    records = doc.get("records", [doc])
    held = [
        (under, value)
        for record in records
        for under, value in _values(record)
        if CONTACT_RE.search(value) and under != "match_values"
    ]
    assert held == []


def test_the_shared_kinds_are_valid_specs() -> None:
    for name, raw in KINDS.items():
        spec = ek.stored_spec(json.dumps(raw))
        assert spec is not None and ek.validate_spec(spec) == [], name


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """Every statement the write sends, on a store that holds nothing yet, with open
    gates, a loaded key and a free lease."""

    async def opened(*_: Any) -> bool:
        return True

    @contextlib.asynccontextmanager
    async def lease(name: str, **_: Any) -> AsyncIterator[None]:
        yield

    async def entity_kind(org: str, namespace: str, kind: str) -> ek.EntitySpec | None:
        spec = ek.stored_spec(json.dumps(KINDS[kind]))
        # A person kind is refused until person erasure covers its records: lifted here,
        # so the contact values of the person records meet the writer too.
        return spec.model_copy(update={"person": False}) if spec else None

    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)
    monkeypatch.setattr(machines, "fleet_at_cached", opened)
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(leases, "cluster_lease", lease)
    monkeypatch.setattr(app, "entity_kind", entity_kind)
    return RecordingCH(strict=False).install(monkeypatch)


async def test_the_seed_written_through_the_writer_stores_no_contact(
    ch: RecordingCH, caplog: pytest.LogCaptureFixture
) -> None:
    org, namespace = SEED["org"], SEED["namespace"]
    batches: dict[tuple[str, str], list[ek.RecordInput]] = defaultdict(list)
    for r in SEED["records"]:
        spec = ek.stored_spec(json.dumps(KINDS[r["kind"]]))
        assert spec is not None
        batches[(r["kind"], r["origin"])].append(
            ek.record_input(
                org,
                r["kind"],
                spec,
                key=r["key"],
                names=r.get("names", ()),
                match_values=r.get("match_values"),
                attributes=r.get("attributes"),
            )
        )
    with caplog.at_level(logging.INFO):
        for (kind, origin), rows in batches.items():
            out = await app.put_records(
                org,
                namespace,
                kind,
                origin,
                rows,
                actor=cli_actor("entity-import"),
                source_class="external",
            )
            assert out.written == len(rows) and not out.refused
    records = ch.inserted("entity_records")
    assert len(records) == len(SEED["records"])
    assert ch.inserted("address_aliases"), "the lookup aliases of the non-contact values"
    assert [r for r in records if r["person_keys"]], "the contact values became person keys"
    for call in ch.calls:
        sent = json.dumps([call.sql, call.params, call.rows], default=str)
        assert not contains_contact(sent), call.table or call.sql[:80]
    assert not contains_contact(caplog.text)
