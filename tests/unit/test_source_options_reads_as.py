"""Where a mirrored source keeps its `reads_as` mapping: a native row in its options
beside the others, an assigned row in its history options beside its discovery switch, a
row whose mapping does not read maps nothing, a retired row keeps none, and only a mirrored
source shared by its namespace or assigned to a worker takes one. Pure: the columns are
built and read back with no store."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import re
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.errors import BadConfigError
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import sources as source_ops
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    decode_assigned_source,
    encode_assigned_source,
    with_options,
    with_reads_as,
)
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    NAMESPACE_ACCESS,
    READS_AS,
    KnowledgeSource,
    json_object,
    retired,
    stored_reads_as,
    with_option,
)
from server.knowledge.store import sources as store
from tests.unit.ch_fake import RecordingCH

SID = "11111111-2222-4333-8444-555555555555"


def test_a_stored_mapping_reads_back_and_one_that_does_not_maps_nothing() -> None:
    stored = with_option("{}", READS_AS, {"support": ("group:eng",)})
    assert stored_reads_as(json_object(stored)) == {"support": ("group:eng",)}
    assert stored_reads_as(json_object("{}")) == {}
    assert stored_reads_as(json_object("not json")) == {}
    # A value that no longer parses reads as None: the store maps nothing for it.
    assert stored_reads_as({READS_AS: {"Bad Label": ["group:eng"]}}) is None
    assert stored_reads_as({READS_AS: ["group:eng"]}) is None


def test_an_option_set_keeps_every_other_key_and_an_empty_one_drops_its_key() -> None:
    both = with_option('{"discover_org_wide":true}', READS_AS, {"support": ["group:eng"]})
    assert json.loads(both) == {"discover_org_wide": True, READS_AS: {"support": ["group:eng"]}}
    assert with_option(both, READS_AS, {}) == '{"discover_org_wide":true}'
    assert with_option('{"discover_org_wide":true}', "discover_org_wide", False) == "{}"


def _native(**changes: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {"access": MIRRORED_ACCESS, "credential_mode": "shared"}
    return KnowledgeSource(
        org="acme",
        namespace="docs",
        name="drive",
        kind="gdrive",
        source_id=SID,
        **{**fields, **changes},
    )


def _round_trip(src: KnowledgeSource) -> KnowledgeSource:
    """`src` as the store writes its columns and reads them back."""
    history = src.worker_history
    if history is not None and src.active:
        columns = store._history_columns(src, history)  # as `insert_assigned_source` writes
    else:
        columns = store._raw_columns(src)
    return store._source(store._row(src, columns))


def test_a_native_row_keeps_its_mapping_beside_its_other_options() -> None:
    mapping = {"support": ("group:eng", "user:ann@example.com")}
    src = _native(reads_as=mapping, discover_org_wide=True, mine_decisions=False)
    back = _round_trip(src)
    assert back.reads_as == mapping
    assert back.discover_org_wide and not back.mine_decisions
    assert READS_AS not in store._raw_columns(_native())["options_json"]


def _unread_row() -> dict[str, Any]:
    """A native row whose stored mapping no longer parses."""
    row = store._row(_native(), store._raw_columns(_native()))
    row["options_json"] = json.dumps({READS_AS: {"support": ["team:eng"]}})
    return row


def test_a_row_whose_mapping_does_not_read_maps_nothing(caplog: pytest.LogCaptureFixture) -> None:
    row = _unread_row()
    assert store._source(row).reads_as == {} and store._source(row).reads_as_unread
    assert not store._source(store._row(_native(), store._raw_columns(_native()))).reads_as_unread
    # Logged once per source within the hour, never with the principals it holds.
    said = [r.getMessage() for r in caplog.records if "reads_as" in r.getMessage()]
    assert len(said) == 1 and "team:eng" not in said[0]


def test_an_empty_mapping_clears_a_stored_one_that_does_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `{}` leaves a stored mapping that does not read in place: it decodes as
    no mapping, so a comparison alone writes nothing, and the source keeps the value until
    it is retired."""
    written: list[KnowledgeSource] = []
    monkeypatch.setattr(source_ops, "require_source_admin", AsyncMock())
    monkeypatch.setattr(source_ops, "sources_lease", lambda org, ns: contextlib.nullcontext())
    monkeypatch.setattr(source_ops, "fresh_under_lease", AsyncMock(side_effect=lambda s, op: s))
    monkeypatch.setattr(source_ops.store, "insert_source", AsyncMock(side_effect=written.append))
    sent = KnowledgeSourceUpdateInput(org="acme", namespace="docs", name="drive", reads_as={})

    held = store._source(_unread_row())
    asyncio.run(source_ops._set_reads_as(held, sent, {}))
    (cleared,) = written
    columns = store._raw_columns(cleared)
    assert READS_AS not in columns["options_json"]
    # Read back, it holds no mapping, and `{}` writes nothing more.
    asyncio.run(source_ops._set_reads_as(store._source(store._row(cleared, columns)), sent, {}))
    assert written == [cleared]


def _assigned(**changes: Any) -> KnowledgeSource:
    return encode_assigned_source(
        org="acme",
        namespace="docs",
        name="notes",
        source_id=SID,
        worker_subject="sa:fleet:scout",
        registrant="sa:host-control",
        access=MIRRORED_ACCESS,
        config=AssignedSourceConfig(
            version=1,
            reader="pages",
            ref="notes-1",
            generation=1,
            profile_digest="ab" * 32,
            selection="selected",
            changed_since=False,
            max_documents=2000,
            paused=False,
            permission_lag_bound_s=7200,
        ),
        items=(AssignedItem(id="page-1"),),
        **changes,
    )


def test_an_assigned_row_keeps_its_mapping_and_options_in_its_history_options() -> None:
    mapping = {"support": ("group:eng",)}
    on = with_options(_assigned(), discover_org_wide=True, identity_stream=True)
    row = with_reads_as(on, mapping)
    decode_assigned_source(row)
    back = _round_trip(row)
    assert back.reads_as == mapping and back.discover_org_wide and back.identity_stream
    # A discovery switch keeps the mapping and the identity stream, and a mapping cleared
    # keeps the switches.
    off = _round_trip(with_options(row, discover_org_wide=False))
    assert off.reads_as == mapping and not off.discover_org_wide and off.identity_stream
    cleared = with_reads_as(row, {})
    assert cleared.worker_history is not None
    assert cleared.worker_history.options_json == (
        '{"discover_org_wide":true,"identity_stream":true}'
    )
    assert _assigned(reads_as=mapping, discover_org_wide=True, identity_stream=True) == row


def test_a_retired_row_holds_no_mapping() -> None:
    mapping = {"support": ("user:ann@example.com",)}
    native = retired(_native(reads_as=mapping), pending_delete=True)
    assert native.reads_as == {} and READS_AS not in store._raw_columns(native)["options_json"]
    worker = retired(_assigned(reads_as=mapping, discover_org_wide=True), pending_delete=False)
    assert worker.reads_as == {} and worker.worker_history is not None
    assert worker.worker_history.options_json == '{"discover_org_wide":true}'


def test_the_erasure_writes_retired_an_inactive_row_that_kept_its_mapping() -> None:
    """Fails when the ClickHouse erasure passes over an inactive assigned row whose history
    options still hold a mapping, as a build that does not know the key retires it, or
    when its frozen-row leg under Postgres does."""
    kept = dataclasses.replace(
        _assigned(reads_as={"support": ("user:ann@example.com",)}), active=False
    )
    assert kept.worker_history is not None
    row = store._row(kept, store._history_columns(kept, kept.worker_history))
    for retire, clause in (
        (store.retire_mapped, "NOT active AND JSONHas(options_json, 'reads_as')"),
        (store.retire_frozen, "OR JSONHas(options_json, 'reads_as'))"),
    ):
        ch = RecordingCH().on("FROM loom.knowledge_sources FINAL", [row])
        assert asyncio.run(retire("acme", ["docs"], ch=ch)) == 1
        assert ch.statements(clause)
        (written,) = ch.inserted("loom.knowledge_sources")
        assert READS_AS not in written["options_json"] and not written["active"]


@pytest.mark.parametrize(
    ("changes", "takes"),
    [
        ({}, True),
        ({"access": NAMESPACE_ACCESS}, False),
        ({"credential_mode": "connected", "owner_subject": "ann@example.com"}, False),
        ({"credential_mode": "crawl"}, False),
    ],
)
def test_only_a_shared_mirrored_or_an_assigned_source_takes_a_mapping(
    changes: dict[str, Any], takes: bool
) -> None:
    src = _native(**changes)
    if takes:
        source_ops._require_mappable(src)
        source_ops._require_mappable(_assigned())
    else:
        with pytest.raises(BadConfigError, match="reads_as applies"):
            source_ops._require_mappable(src)


def test_the_audit_row_of_a_mapping_names_counts_and_a_hash_never_a_principal() -> None:
    """Fails when the audit subject of a mapping change stores a principal: the audit log
    outlives the erasure of the people the principals name."""
    principals = ["user:ann@example.com", "group:eng"]
    sent = KnowledgeSourceUpdateInput(
        org="acme", namespace="docs", name="drive", reads_as={"desk": principals}
    )
    subject = source_ops.source_update_audit_subject(
        sent, {"name": "drive", "reads_as": {"desk": principals}}
    )
    assert subject["reads_as"] == {"desk": 2}
    assert re.fullmatch("[0-9a-f]{64}", subject["reads_as_sha256"])
    written = json.dumps(subject)
    assert not any(p in written or p.partition(":")[2] in written for p in principals)


def test_the_label_hint_reads_only_the_labels_of_the_orgs_active_bots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the hint of a mapping change reads bots past the caller's org, or every
    column of every bot, or when a failed read refuses the stored mapping."""
    ch = RecordingCH().on("FROM loom.machine_identities", [{"label": "desk"}])
    ch.install(monkeypatch, "server.auth.machines")
    mapping = {"desk": ("group:eng",), "dsek": ("group:eng",)}
    assert asyncio.run(source_ops._labels_without_bot("acme", mapping)) == ["dsek"]
    (read,) = ch.statements("FROM loom.machine_identities")
    assert read.params == {"org": "acme"} and "active = 1" in read.sql
    assert "arrayJoin(reads_as)" in read.sql and "*" not in read.sql
    assert asyncio.run(source_ops._labels_without_bot("acme", {})) == []

    monkeypatch.setattr(
        source_ops.machines, "declared_labels", AsyncMock(side_effect=ConnectionError)
    )
    assert asyncio.run(source_ops._labels_without_bot("acme", mapping)) is None
