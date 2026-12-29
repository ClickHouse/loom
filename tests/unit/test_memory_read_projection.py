"""What a read returns: `fields` on memory.get / bulk_get /
list, `tags` on memory.list and memory.ask, and memory.search's defaults at
every top_k (the write-time clip, no per-hit explanation unless `explain`).

Every knob is opt-in and the payload with nothing set is byte-identical to
what every existing client saw — the tests here pin that first.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.core.errors import ValidationError
from server.core.tag_sql import TagFilter, tag_where
from server.memory.api.models_ask import MemoryAskInput
from server.memory.api.models_bulk import MemoryBulkGetInput
from server.memory.api.models_common import PAST_TIME_ITEM_FIELDS, PrivateNoteOptional
from server.memory.api.models_crud import (
    CodeStateOptional,
    DependenciesOptional,
    MemoryGetInput,
    MemoryGetOutput,
    MemoryListInput,
    MemoryListOutput,
    _MemoryListEntry,
)
from server.memory.api.models_declassify import LabelView
from server.memory.api.models_kinds import kind_state
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.api.models_trust import (
    DECISION_ROW_EXTRAS,
    DECISION_TRUST_FIELDS,
    PEOPLE_SERVED,
)
from server.memory.domain.event_refs import EventRef
from server.memory.domain.record_kinds import PRIVATE_TO
from server.memory.store.rows import MemoryRow
from server.operations import read_projection

# ------------------------------------------------------------- defaults


def test_new_input_fields_default_off() -> None:
    assert MemoryGetInput(org="o", namespace="n", agent="a", memory_key="k").fields == []
    assert MemoryListInput(org="o", namespace="n", agent="a").fields == []
    assert MemoryListInput(org="o", namespace="n", agent="a").tags == []
    assert MemoryBulkGetInput(org="o", namespace="n", agent="a", memory_keys=["k"]).fields == []
    assert MemorySearchInput(org="o", namespace="n", query="q").explain is None
    ask = MemoryAskInput(org="o", namespace="n", agent="a", query="q")
    assert ask.tags == [] and ask.tags_soft is False and ask.tag_boost is None


# `instruction_refs` is left out while the memory has none: an org that never synced an
# instruction file pays no tokens for it. `events` likewise while the memory names no PR
# or issue, the upstream changes while nothing it rests on changed, the scope fields while
# it applies everywhere, the code state while it is linked to no code, and the changed
# dependencies while none changed. A row that is no decision carries no decision trust
# field, no review field and no `use_guidance`, and a row of no kind no `kind_state`.
_UNSCOPED = {"fact_scope", "fact_branch", "fact_scope_label", "fact_scope_ended"}
_REVIEW_FIELDS = {
    "reviews",
    "review_actions",
    "review_kinds",
    "proposed_revision",
    "review_refusals",
    "review_refusal_text",
    "caller_participant",
    "caller_review",
}
# What a plain get does not carry: `canonical_key` (only on a duplicate row),
# `resolved_from` (only on a followed read), `next` (only on a miss of a get that named no
# user), the fields of an answer for another time (only with a time field), and the fields
# left out while empty (above).
_NOT_ON_A_PLAIN_READ = {
    "canonical_key",
    "resolved_from",
    "next",
    "searched",  # only on a miss
    "namespace",  # only when a private note answers for a team key
    "coverage",
    "instruction_refs",
    "events",
    "upstream_changes",
    "upstream_changes_more",
    "names_replaced",  # only when the memory names something a replaced decision was about
    "names_replaced_more",
    "entity_types",  # only with `with_entity_types`
    *_UNSCOPED,
    *PrivateNoteOptional.model_fields,
    *CodeStateOptional.model_fields,
    *DependenciesOptional.model_fields,
    *PAST_TIME_ITEM_FIELDS,
    *DECISION_TRUST_FIELDS,
    *DECISION_ROW_EXTRAS,
    *PEOPLE_SERVED,  # only on a decision
    "lineage_folded",  # only on a decision with a source folded past the lineage limit
    *_REVIEW_FIELDS,
    "use_guidance",
    "kind_state",
    "shared",  # only on a read with include_shared
    "embedding_models",  # only on a read with include_embedding_models
    "evidence_class",  # only when the writer declared one
    "label",  # only on a labelled row
    "files",  # only when the memory names one
    "audience",  # only on an answer to a request that named an audience
    "protected",  # only on a memory the namespace's protection covers
    "searched",  # only on `found: false`, where the read looked
    "namespace",  # only on a private note that answers for a key the namespace lacks
    "applied",  # only on a request whose per-item scope counts what it leaves out
    *PrivateNoteOptional.model_fields,  # only on a person's private note
}
# What an entry of a list with no time field never carries: the item fields and the
# provenance of the version a list at another time serves; `instruction_refs` while the
# memory has none; the scope fields while it applies everywhere; the code state while it is
# linked to no code; the decision trust fields on a row that is no decision; `kind_state`
# on a row of no kind; `protected` on a memory the namespace's protection does not cover;
# `expired` on a memory not past its expiry; `restore_refused` on a row a restore would not
# refuse or that was not checked; `label` on a row with no label, and the private note's
# fields on any other row.
_NOT_ON_TODAYS_LIST = {
    "expired",  # only on a row past its expiry
    "canonical_key",
    "actor",
    "source_class",
    "valid_to",
    "label",
    "instruction_refs",
    "kind_state",
    "protected",
    "expired",
    "restore_refused",
    *_UNSCOPED,
    *PrivateNoteOptional.model_fields,
    *CodeStateOptional.model_fields,
    *PAST_TIME_ITEM_FIELDS,
    *DECISION_TRUST_FIELDS,
    *PrivateNoteOptional.model_fields,
}


# A label as a read serves it for the namespace `hr`, on a row its reader can neither
# disclose nor share, nor ask to have published.
_HR_LABEL = {
    "namespaces": ["hr"],
    "person_only": False,
    "lapsed": [],
    "can_disclose": False,
    "disclosure_target": None,
    "can_share": False,
    "can_request_publication": False,
}


def _get_out(**kw: Any) -> MemoryGetOutput:
    return MemoryGetOutput(
        found=True,
        memory_id="m1",
        value={"a": 1},
        memory_type="semantic",
        tags=["kind:lesson", "subsystem:Storages"],
        status="active",
        recall_count=3,
        created_at=datetime(2026, 9, 1),
        **kw,
    )


def test_get_payload_without_fields_is_unchanged() -> None:
    plain = _get_out().model_dump(mode="json")
    # every declared field is on the wire, except those `_NOT_ON_A_PLAIN_READ` names
    assert set(plain) == set(MemoryGetOutput.model_fields) - _NOT_ON_A_PLAIN_READ
    assert "_projection" not in plain


def test_read_payloads_keep_the_fields_that_explain_a_miss_or_a_private_hit() -> None:
    miss = MemoryGetOutput(found=False, searched="team and private notes")
    assert miss.model_dump(mode="json")["searched"] == "team and private notes"
    note = MemoryGetOutput(found=True, namespace="personal", tags=["private-to:team"])
    hit = note.model_dump(mode="json")
    assert (hit["namespace"], hit["private"], hit["private_to"]) == ("personal", True, "team")


def test_list_payload_keeps_private_and_expired_marks() -> None:
    entry = _MemoryListEntry(
        memory_key="lesson_1",
        memory_type="semantic",
        confidence=1.0,
        version=1,
        created_at=datetime(2026, 9, 1),
        tags=["private-to:team"],
        expired=True,
    ).model_dump(mode="json")
    assert (entry["private"], entry["private_to"], entry["expired"]) == (True, "team", True)


def test_get_events_ride_only_when_the_memory_names_one() -> None:
    """A memory that names no PR or issue, and every bulk_get entry, answer with no
    `events` key, so none reads as "names no PR" while it may."""
    assert "events" not in _get_out().model_dump(mode="json")
    ref = EventRef(ref="#1", kind="pr", state="merged", marks=True)
    assert _get_out(events=[ref]).model_dump(mode="json")["events"] == [ref.model_dump(mode="json")]


def test_a_label_rides_only_on_a_labelled_row() -> None:
    """A row with no label answers with no `label` key, so none reads as labelled; a
    labelled row's get and list entry name the namespaces a reader must read."""
    assert "label" not in _get_out().model_dump(mode="json")
    labelled = _get_out(label=LabelView(namespaces=["hr"]))
    assert labelled.model_dump(mode="json")["label"] == _HR_LABEL
    entry = _MemoryListEntry(
        memory_key="lesson_1",
        memory_type="semantic",
        confidence=1.0,
        version=1,
        created_at=datetime(2026, 9, 1),
        label=LabelView(namespaces=["hr"]),
    )
    assert entry.model_dump(mode="json")["label"] == _HR_LABEL


def test_get_files_ride_only_when_the_memory_names_one() -> None:
    assert "files" not in _get_out().model_dump(mode="json")
    out = _get_out(files=["src/retry.py"])
    assert out.model_dump(mode="json")["files"] == ["src/retry.py"]
    out._projection = read_projection.resolve(
        MemoryGetOutput, ["files"], always=read_projection.GET_ALWAYS
    )
    assert out.model_dump(mode="json") == {
        "found": True,
        "unchanged": False,
        "source_class": "",
        "files": ["src/retry.py"],
    }


def test_get_projection_keeps_found_the_class_and_requested_only() -> None:
    """A projected answer keeps the memory's class, by which the prompt fence tells a
    copied memory's text, beside what says it was found and the fields named."""
    out = _get_out()
    out._projection = read_projection.resolve(
        MemoryGetOutput, ["value", "tags"], always=read_projection.GET_ALWAYS
    )
    dumped = out.model_dump(mode="json")
    assert dumped == {
        "found": True,
        "unchanged": False,
        "source_class": "",
        "value": {"a": 1},
        "tags": ["kind:lesson", "subsystem:Storages"],
    }
    # json.dumps parity: the projection survives the transport's mode="json" dump
    assert json.loads(json.dumps(dumped)) == dumped


@pytest.mark.parametrize("always", [read_projection.GET_ALWAYS, read_projection.GET_AT_ALWAYS])
def test_a_projected_get_echoes_the_audience_it_was_served_for(always: frozenset[str]) -> None:
    """Fails when `fields` drops the audience echo the transport sets on a memory.get
    answer: a client that named an audience reads an answer without it as one kept to no
    audience."""
    from server.auth import reach
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    out = _get_out()
    out._projection = read_projection.resolve(MemoryGetOutput, ["value"], always=always)
    with reach.bound(reach.Reach(org="o", audience=reach.parse_audience("group:g"))):
        echoed = gates.echoed(OPERATIONS_BY_NAME["memory.get"], out)
    dumped = echoed.model_dump(mode="json")
    assert dumped["audience"] == "group:g" and dumped["value"] == {"a": 1}
    assert "tags" not in dumped and "audience" not in out.model_dump(mode="json")


def test_a_projection_of_an_answer_for_another_time_keeps_what_says_how_to_read_it() -> None:
    """With a time field the whitelist also keeps the verdict, `withheld` (why a `value`
    answer has no text) and `since` (the key was deleted after the version served), for
    a memory.get answer and a memory.bulk_get entry alike."""
    always = read_projection.GET_AT_ALWAYS
    assert always == read_projection.GET_ALWAYS | {"verdict", "withheld", "since"}
    keep = read_projection.resolve(MemoryGetOutput, ["value"], always=always)
    refused = MemoryGetOutput(found=True, verdict="value", withheld="refused", since="changed")
    refused._projection = keep
    # a bulk entry carries no coverage of its own: the serializer drops the unset block
    assert keep is not None and "coverage" in keep
    assert refused.model_dump(mode="json") == {
        "found": True,
        "unchanged": False,
        "source_class": "",
        "verdict": "value",
        "value": None,
        "withheld": "refused",
        "since": "changed",
    }
    served = _get_out(verdict="value", since="deleted")
    served._projection = keep
    dumped = served.model_dump(mode="json")
    assert (dumped["value"], dumped["since"], dumped["withheld"]) == ({"a": 1}, "deleted", None)
    absent = MemoryGetOutput(found=False, verdict="no_recorded_assertion")
    absent._projection = keep
    assert absent.model_dump(mode="json") == {
        "found": False,
        "unchanged": False,
        "source_class": "",
        "verdict": "no_recorded_assertion",
        "value": None,
        "withheld": None,
        "since": None,
    }


def test_unknown_field_is_a_422_not_a_silent_drop() -> None:
    with pytest.raises(ValidationError) as ei:
        read_projection.resolve(
            MemoryGetOutput, ["value", "nope"], always=read_projection.GET_ALWAYS
        )
    assert ei.value.status_code == 422
    assert ei.value.extra["unknown_fields"] == ["nope"]
    assert (ei.value.extra["reason"], ei.value.extra["field"]) == ("unknown_field", "nope")
    assert ei.value.message == (
        "fields: unknown field nope; known_fields lists the fields this op serves."
    )


def test_empty_fields_means_no_projection() -> None:
    assert read_projection.resolve(MemoryGetOutput, [], always=read_projection.GET_ALWAYS) is None
    assert read_projection.resolve(MemoryGetOutput, None, always=read_projection.GET_ALWAYS) is None


def test_list_entry_projection_always_keeps_memory_key_sensitivity_and_stage() -> None:
    e = _MemoryListEntry(
        memory_key="lesson_1",
        memory_type="semantic",
        confidence=1.0,
        version=1,
        created_at=datetime(2026, 9, 1),
        tags=["kind:false_positive"],
        value="never flag X",
    )
    assert (
        set(e.model_dump(mode="json")) == set(_MemoryListEntry.model_fields) - _NOT_ON_TODAYS_LIST
    )
    e._projection = read_projection.resolve(
        _MemoryListEntry, ["value", "tags"], always=read_projection.LIST_ENTRY_ALWAYS
    )
    # `sensitivity` too: a reader never names it, so it never 422s on an older replica;
    # `said_by` and `stage` too, so a projected list still says which rows nobody decided
    assert e.model_dump(mode="json") == {
        "memory_key": "lesson_1",
        "sensitivity": "",
        "said_by": "",
        "stage": "",
        "tags": ["kind:false_positive"],
        "value": "never flag X",
    }
    # through the envelope too
    out = MemoryListOutput(entries=[e], truncated=False)
    entry = out.model_dump(mode="json")["entries"][0]
    assert set(entry) == {"memory_key", "sensitivity", "said_by", "stage", "tags", "value"}


def test_a_projection_keeps_the_fields_a_plain_read_leaves_out_while_unset() -> None:
    """`searched`, `namespace`, `expired` and the private note's fields are left out of a
    plain answer while unset (above). Once set, a projection that names none of them still
    carries each, so no reader names one in `fields`, which a replica of the previous build
    would refuse with a 422."""
    tags = [f"{PRIVATE_TO}team"]
    got = MemoryGetOutput(
        found=True,
        memory_id="m1",
        value={"a": 1},
        memory_type="semantic",
        tags=tags,
        created_at=datetime(2026, 9, 1),
        searched="Looked in n and your private notes.",
        namespace="me",
    )
    got._projection = read_projection.resolve(
        MemoryGetOutput, ["value"], always=read_projection.GET_ALWAYS
    )
    kept = got.model_dump(mode="json")
    assert {"searched", "namespace", *PrivateNoteOptional.model_fields} <= set(kept)
    entry = _MemoryListEntry(
        memory_key="k",
        memory_type="semantic",
        confidence=1.0,
        version=1,
        created_at=datetime(2026, 9, 1),
        tags=tags,
        value="v",
        expired=True,
    )
    entry._projection = read_projection.resolve(
        _MemoryListEntry, ["value"], always=read_projection.LIST_ENTRY_ALWAYS
    )
    assert {"expired", *PrivateNoteOptional.model_fields} <= set(entry.model_dump(mode="json"))


def test_a_projected_list_entry_keeps_kind_state() -> None:
    tags = ["kind-status:refuted", "kind-status-by:exp:ledger-run", "kind-status-on:2026-09-02"]
    e = _MemoryListEntry(
        memory_key="hyp:ledger-latency",
        memory_type="hypothesis",
        confidence=1.0,
        version=1,
        created_at=datetime(2026, 9, 1),
        tags=tags,
        kind_state=kind_state("hypothesis", tags),
        value="Ledger writes are slow because of the row lock",
    )
    e._projection = read_projection.resolve(
        _MemoryListEntry, ["value"], always=read_projection.LIST_ENTRY_ALWAYS
    )
    # No reader names it, as none names `stage`: a replica without the field refuses the name.
    assert e.model_dump(mode="json")["kind_state"] == {
        "kind": "hypothesis",
        "status": "refuted",
        "status_by": "exp:ledger-run",
        "status_on": "2026-09-02",
        "set_aside": None,
    }


@pytest.mark.parametrize(
    ("model", "always"),
    [
        (MemoryGetOutput, read_projection.GET_ALWAYS),  # a memory.bulk_get entry is one too
        (_MemoryListEntry, read_projection.LIST_ENTRY_ALWAYS),
    ],
)
def test_a_projection_keeps_the_label_of_a_labelled_row(
    model: type[MemoryGetOutput] | type[_MemoryListEntry], always: frozenset[str]
) -> None:
    """Fails when `fields` that names other fields drops a labelled row's `label` from a
    memory.get answer or a memory.list entry, whose text then reads as hidden from no
    reader, when MCP's lean view drops it, or when a row with no label answers one."""
    from server.transport import lean_results

    def served(label: LabelView | None) -> dict[str, Any]:
        if model is MemoryGetOutput:
            out: MemoryGetOutput | _MemoryListEntry = _get_out(label=label)
        else:
            out = _MemoryListEntry(
                memory_key="lesson_1",
                memory_type="semantic",
                confidence=1.0,
                version=1,
                created_at=datetime(2026, 9, 1),
                value="never flag X",
                label=label,
            )
        out._projection = read_projection.resolve(model, ["value"], always=always)
        return out.model_dump(mode="json")

    labelled = served(LabelView(namespaces=["hr"]))
    assert labelled["label"] == _HR_LABEL
    assert "value" in labelled and "tags" not in labelled
    # The lean shape drops the empty list and the null, never a false.
    assert lean_results.lean(labelled)["label"] == {
        "namespaces": ["hr"],
        "person_only": False,
        "can_disclose": False,
        "can_share": False,
        "can_request_publication": False,
    }
    assert "label" not in served(None)


def test_stage_always_on_list_entries() -> None:
    def entry(**kw: Any) -> _MemoryListEntry:
        return _MemoryListEntry(
            memory_key="ci_cache",
            memory_type="decision",
            confidence=1.0,
            version=1,
            created_at=datetime(2026, 9, 1),
            tags=["source:claude-code", "source_role:assistant"],
            value="Move CI caching to a Redis sidecar",
            **kw,
        )

    e = entry()
    assert (e.said_by, e.stage) == ("assistant", "undecided")
    e._projection = read_projection.resolve(
        _MemoryListEntry, ["value"], always=read_projection.LIST_ENTRY_ALWAYS
    )
    dumped = e.model_dump(mode="json")
    assert (dumped["said_by"], dumped["stage"]) == ("assistant", "undecided")
    assert entry(pinned=True).stage == "decided"
    assert entry(verification="human").stage == "decided"


# ------------------------------------------------------------- handlers


def _row(key: str, **kw: Any) -> MemoryRow:
    base = dict(
        memory_id="00000000-0000-0000-0000-000000000001",
        memory_key=key,
        value={"v": key},
        memory_type="semantic",
        confidence=0.7,
        version=5,
        created_at=datetime(2026, 9, 1),
        updated_at=None,
        expires_at=None,
        valid_at=None,
        valid_to=None,
        pinned=False,
        agent="clickgap",
        status="active",
        tags=["plane:finding", "subsystem:Types"],
        entities=[],
        char_limit=None,
        verified_by="",
        verified_at=None,
        verified_sha256="",
        sensitivity="",
        recall_count=2,
        last_recalled_at=None,
        # written in Loom: a projected read keeps the class each row stores
        source_class="asserted",
    )
    base.update(kw)
    return MemoryRow(org="o", namespace="ns", user_id="-", session_id="-", **base)


@pytest.mark.asyncio
async def test_handle_memory_get_projects_and_validates_before_the_read(monkeypatch) -> None:
    from server.memory import store as memory_repo
    from server.memory.app import handlers as H

    calls: list[str] = []

    async def fake_get_by_key(identity, key, **kw):
        calls.append(key)
        return _row(key)

    monkeypatch.setattr(memory_repo, "get_by_key", fake_get_by_key)
    inp = MemoryGetInput(
        org="o",
        namespace="n",
        agent="clickgap",
        memory_key="finding_1",
        fields=["value", "tags", "status"],
    )
    out = await H.handle_memory_get(inp)
    dumped = out.model_dump(mode="json")
    assert dumped == {
        "found": True,
        "unchanged": False,
        "source_class": "asserted",
        "value": {"v": "finding_1"},
        "tags": ["plane:finding", "subsystem:Types"],
        "status": "active",
    }
    # in-process readers still see every attribute
    assert out.memory_id and out.version == 5

    calls.clear()
    with pytest.raises(ValidationError):
        await H.handle_memory_get(
            MemoryGetInput(
                org="o", namespace="n", agent="clickgap", memory_key="k", fields=["bogus"]
            )
        )
    assert calls == []  # rejected before any statement ran

    # unset: the same row, the whole payload
    full = await H.handle_memory_get(
        MemoryGetInput(org="o", namespace="n", agent="clickgap", memory_key="finding_1")
    )
    assert (
        set(full.model_dump(mode="json"))
        == set(MemoryGetOutput.model_fields) - _NOT_ON_A_PLAIN_READ
    )


@pytest.mark.asyncio
async def test_memory_get_reads_links_only_when_its_fields_show_code(monkeypatch) -> None:
    from server.memory import store as memory_repo
    from server.memory.app import handlers as H

    read: list[str] = []

    async def get_by_key(identity, key, **kw):
        return _row(key)

    async def read_states(op, org, rows, *, within_s):
        read.append(op)
        return {}

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(H, "read_states", read_states)
    for fields in (["value"], [], ["value", "code"], ["code_state"], ["changed_since"]):
        await H.handle_memory_get(
            MemoryGetInput(org="o", namespace="n", agent="a", memory_key="k", fields=fields)
        )
    assert read == ["memory.get"] * 4


@pytest.mark.asyncio
async def test_memory_get_reads_instruction_refs_only_when_its_fields_show_them(
    monkeypatch,
) -> None:
    from server.memory import store as memory_repo
    from server.memory.app import handlers as H
    from server.memory.app import instructions

    read: list[str] = []

    async def get_by_key(identity, key, **kw):
        return _row(key)

    async def refs_of(org, namespace, memory_id, sha, *, op):
        read.append(op)
        return []

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(instructions, "instruction_refs_of", refs_of)
    for fields in (["value"], [], ["value", "instruction_refs"]):
        await H.handle_memory_get(
            MemoryGetInput(org="o", namespace="n", agent="a", memory_key="k", fields=fields)
        )
    assert read == ["memory.get", "memory.get"]


@pytest.mark.asyncio
async def test_handle_memory_bulk_get_projects_every_entry(monkeypatch) -> None:
    from server.memory import store as memory_repo
    from server.memory.app import query as Q

    async def fake_get_many(identity, keys, **kw):
        return [_row(k) for k in keys if k != "missing"]

    monkeypatch.setattr(memory_repo, "get_many_by_keys", fake_get_many)
    out = await Q.handle_memory_bulk_get(
        MemoryBulkGetInput(
            org="o",
            namespace="n",
            agent="clickgap",
            memory_keys=["a", "b", "missing"],
            fields=["value"],
        )
    )
    dumped = out.model_dump(mode="json")
    assert dumped["missing"] == ["missing"]
    assert dumped["results"] == {
        "a": {"found": True, "unchanged": False, "source_class": "asserted", "value": {"v": "a"}},
        "b": {"found": True, "unchanged": False, "source_class": "asserted", "value": {"v": "b"}},
    }


@pytest.mark.asyncio
async def test_a_bulk_read_refuses_a_whitelist_naming_a_people_field() -> None:
    """Fails when memory.bulk_get takes a decision's people field in `fields`: it serves
    none, so the name would answer nothing where an unknown name answers a 422."""
    from server.memory.app import query as Q

    sent = MemoryBulkGetInput(org="o", namespace="n", agent="a", memory_keys=["a"], fields=[])
    for name in PEOPLE_SERVED:
        with pytest.raises(ValidationError) as ei:
            await Q.handle_memory_bulk_get(sent.model_copy(update={"fields": ["value", name]}))
        assert ei.value.extra["unknown_fields"] == [name]


class _CH:
    """Records statements; answers the list reads with two rows."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None):
        self.calls.append((sql, params or {}))
        if "FROM loom.memory FINAL" in sql and "count()" not in sql:
            return [
                {
                    # the full loom.memory column set the recency path hydrates,
                    # plus the score path's preview / counter columns
                    "memory_id": "00000000-0000-0000-0000-000000000001",
                    "org": "o",
                    "namespace": "n",
                    "agent": "clickgap",
                    "user_id": "-",
                    "session_id": "-",
                    "memory_key": "lesson_1",
                    "memory_type": "semantic",
                    "confidence": 0.7,
                    "version": 1,
                    "pinned": 0,
                    "created_at": datetime(2026, 9, 1),
                    "updated_at": None,
                    "expires_at": None,
                    "valid_at": None,
                    "tombstoned_at": None,
                    "status": "active",
                    "run_id": "-",
                    "source_trace": "",
                    "tags": ["kind:false_positive"],
                    "entities": [],
                    "value": '"never flag X"',
                    "value_truncated": 0,
                    "verified_by": "",
                    "verified_at": None,
                    "verified_sha256": "",
                    "content_sha256": "",
                    "actor": "",
                    "source_class": "asserted",
                    "evidence_count": 1,
                    "recall_count": 4,
                    "last_recalled_at": None,
                }
            ]
        if "(memory_id, version) IN {pairs:" in sql:
            # the recency page's fetch of the located row's preview
            return [
                {
                    "memory_id": "00000000-0000-0000-0000-000000000001",
                    "version": 1,
                    "value_preview": '"never flag X"',
                }
            ]
        return []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None):
        self.calls.append((sql, params or {}))
        return {"n": 1}


# memory.list's tag predicate: both sides lowercased.
_ANY_CASE_TAGS = tag_where(TagFilter(("x",), "folded_any"), {})


@pytest.mark.asyncio
async def test_list_tags_filter_is_the_any_case_predicate_on_both_paths(monkeypatch) -> None:
    from server.memory.app import query as Q
    from server.memory.store import reads

    ch = _CH()
    monkeypatch.setattr(Q, "get_client", lambda: ch)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(Q, "_record_read_exposure", lambda *a, **k: None)
    monkeypatch.setattr(Q, "_cap_viewer_list_limit", lambda i: i)

    # recency path: list + count + today all carry the predicate
    await Q.handle_memory_list(
        MemoryListInput(
            org="o",
            namespace="n",
            agent="clickgap",
            prefix="lesson_",
            limit=40,
            tags=["kind:false_positive", "kind:maintainer_preference"],
            fields=["value", "tags"],
        )
    )
    recency = [(s, p) for s, p in ch.calls if "FROM loom.memory FINAL" in s]
    assert len(recency) == 3
    for sql, params in recency:
        assert _ANY_CASE_TAGS in sql
        assert params["tags"] == ["kind:false_positive", "kind:maintainer_preference"]
        assert "PREWHERE" not in sql

    # score path
    ch.calls.clear()
    out = await Q.handle_memory_list(
        MemoryListInput(
            org="o",
            namespace="n",
            agent="clickgap",
            sort_by="score",
            limit=10,
            tags=["kind:false_positive"],
            fields=["value"],
        )
    )
    score = [(s, p) for s, p in ch.calls if "FROM loom.memory FINAL" in s]
    assert len(score) == 2 and all(_ANY_CASE_TAGS in s for s, _ in score)
    dumped = out.model_dump(mode="json")
    assert dumped["entries"] == [
        {
            "memory_key": "lesson_1",
            "value": "never flag X",
            "sensitivity": "",
            "said_by": "",
            "stage": "",
        }
    ]

    # no tags, no fields: no predicate, the whole entry
    ch.calls.clear()
    out = await Q.handle_memory_list(
        MemoryListInput(org="o", namespace="n", agent="clickgap", limit=5)
    )
    assert all("hasAny" not in s for s, _ in ch.calls)
    assert (
        set(out.model_dump(mode="json")["entries"][0])
        == set(_MemoryListEntry.model_fields) - _NOT_ON_TODAYS_LIST
    )


@pytest.mark.asyncio
async def test_a_projected_get_and_bulk_get_serve_the_label_of_a_row_read_labelled(
    monkeypatch,
) -> None:
    """Fails when memory.get or memory.bulk_get, sent `fields` that names other fields,
    drops the `label` of a row its read returns with label entries, or serves a row read
    with none a `label`."""
    from server.memory import store as memory_repo
    from server.memory.app import handlers as H
    from server.memory.app import query as Q

    # Each row has an id of its own: a bulk read looks a row's label up by it.
    ids = {
        "labelled": "00000000-0000-0000-0000-00000000000a",
        "plain": "00000000-0000-0000-0000-00000000000b",
    }

    def stored(key: str) -> MemoryRow:
        return _row(key, memory_id=ids[key], input_namespaces=["hr#1"] if key == "labelled" else [])

    async def get_by_key(identity, key, **kw):
        return stored(key)

    async def get_many(identity, keys, **kw):
        return [stored(k) for k in keys]

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    monkeypatch.setattr(memory_repo, "get_many_by_keys", get_many)
    for key, kept in (("labelled", {"label": _HR_LABEL}), ("plain", {})):
        got = await H.handle_memory_get(
            MemoryGetInput(org="o", namespace="n", agent="a", memory_key=key, fields=["value"])
        )
        assert got.model_dump(mode="json") == {
            "found": True,
            "unchanged": False,
            "source_class": "asserted",
            "value": {"v": key},
            **kept,
        }
    bulk = await Q.handle_memory_bulk_get(
        MemoryBulkGetInput(
            org="o", namespace="n", agent="a", memory_keys=["labelled", "plain"], fields=["value"]
        )
    )
    results = bulk.model_dump(mode="json")["results"]
    assert results["labelled"]["label"] == _HR_LABEL and "label" not in results["plain"]


# ------------------------------------------------------------- search defaults


def _hit(key: str) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt="x" * 400,
        distance=0.2,
        similarity=0.8,
        explanation="dense leg, rank 1",
        score_components={"rank_score": 0.8, "similarity": 0.8},
    )


def _inp(**kw: Any) -> MemorySearchInput:
    return MemorySearchInput(org="o", namespace="n", query="q", **kw)


@pytest.mark.asyncio
@pytest.mark.parametrize("top_k", [5, 50, 500])
async def test_an_unpinned_search_keeps_the_write_time_clip_at_every_top_k(
    monkeypatch, top_k: int
) -> None:
    """Settling a request leaves an unpinned `bodies` unset at any `top_k`, so the hits
    carry memory.search's default, the write-time clip: fails when a large `top_k`
    swaps in another tier."""
    from server.memory.app import namespace_retrieval_defaults
    from server.memory.app.search.request import _resolve_search_input

    async def none(_org: str, _ns: str) -> None:
        return None

    monkeypatch.setattr(namespace_retrieval_defaults, "resolve", none)
    settled, *_ = await _resolve_search_input(_inp(top_k=top_k))
    assert settled.top_k == top_k and settled.bodies == "full"
    assert "bodies" not in settled.model_fields_set


@pytest.mark.parametrize("top_k", [10, 50])
def test_explanation_rides_the_wire_only_under_explain(top_k: int) -> None:
    """`explanation` and `score_components` leave the wire unless the call sends
    `explain: true`, at every `top_k`; in-process readers keep them."""
    from server.memory.app.search import request as S

    def dumped(inp: MemorySearchInput) -> dict[str, Any]:
        hits = [_hit("a")]
        S.apply_explain_default(hits, inp)
        out = MemorySearchOutput(results=hits, embedding_model="m")
        return out.model_dump(mode="json")["results"][0]

    for unset in (_inp(top_k=top_k), _inp(top_k=top_k, explain=False)):
        served = dumped(unset)
        assert "explanation" not in served and "score_components" not in served
        assert served["memory_key"] == "a" and "rank_score" in served
    kept = dumped(_inp(top_k=top_k, explain=True))
    assert kept["explanation"] == "dense leg, rank 1" and kept["score_components"]
    hits = [_hit("a")]
    S.apply_explain_default(hits, _inp(top_k=top_k))
    assert hits[0].explanation == "dense leg, rank 1"


def test_wire_hit_without_elision_is_unchanged() -> None:
    d = _hit("a").model_dump(mode="json")
    assert d["explanation"] == "dense leg, rank 1" and "_elide" not in d


# ------------------------------------------------------------- ask


def test_ask_tags_ride_the_retrieval_leg_as_searchs_predicate() -> None:
    from server.memory.app.ask.handler import _body_kwargs, _tag_kwargs

    plain = MemoryAskInput(org="o", namespace="n", agent="a", query="q")
    assert _tag_kwargs(plain) == {}
    hard = MemoryAskInput(org="o", namespace="n", agent="a", query="q", tags=["subsystem:Storages"])
    assert _tag_kwargs(hard) == {"tags": ["subsystem:Storages"], "tags_soft": False}
    soft = MemoryAskInput(
        org="o",
        namespace="n",
        agent="a",
        query="q",
        tags=["subsystem:Storages"],
        tags_soft=True,
        tag_boost=0.5,
    )
    assert _tag_kwargs(soft) == {
        "tags": ["subsystem:Storages"],
        "tags_soft": True,
        "tag_boost": 0.5,
    }
    # the leg the ask builds accepts them
    MemorySearchInput(org="o", namespace="n", query="q", **_tag_kwargs(soft))
    # an ask never reads the excerpt tier: unset bodies pin "full" on the leg
    assert _body_kwargs(plain) == {"bodies": "full"}
    assert _body_kwargs(
        MemoryAskInput(org="o", namespace="n", agent="a", query="q", bodies="none")
    ) == {"bodies": "none"}


def test_context_pack_pins_full_bodies() -> None:
    import inspect

    from server.memory.app import context_pack as context

    assert 'bodies="full"' in inspect.getsource(context)


@pytest.mark.asyncio
async def test_undecided_only_reaches_every_list_path(monkeypatch) -> None:
    from server.memory.app import past_time_list
    from server.memory.app import query as Q
    from server.memory.domain import memory_stage
    from server.memory.store import reads

    ch = _CH()
    monkeypatch.setattr(Q, "get_client", lambda: ch)
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    monkeypatch.setattr(Q, "_record_read_exposure", lambda *a, **k: None)
    monkeypatch.setattr(Q, "_cap_viewer_list_limit", lambda i: i)

    def listing(**kw: Any) -> MemoryListInput:
        return MemoryListInput(org="o", namespace="n", agent="a", undecided_only=True, **kw)

    # the page read and both counts
    await Q.handle_memory_list(listing(limit=5))
    reads_ = [s for s, _ in ch.calls if "FROM loom.memory FINAL" in s]
    assert len(reads_) == 3 and all(memory_stage.UNDECIDED_SQL in s for s in reads_)
    # the hidden-keys count of a prefix read that finds nothing
    ch.calls.clear()
    monkeypatch.setattr(ch, "query_one", _no_rows_count(ch))
    await Q.handle_memory_list(listing(prefix="none_", limit=5))
    counts = [s for s, _ in ch.calls if "count()" in s]
    assert len(counts) == 3 and all(memory_stage.UNDECIDED_SQL in s for s in counts)
    # the score path
    ch.calls.clear()
    await Q.handle_memory_list(listing(sort_by="score", limit=5))
    score = [s for s, _ in ch.calls if "FROM loom.memory FINAL" in s]
    assert score and all(memory_stage.UNDECIDED_SQL in s for s in score)

    # a list at another time keeps the rows `row_stage` reads undecided
    assistant = ["source:claude-code", "source_role:assistant"]
    row = MemoryRow(
        org="o",
        namespace="n",
        agent="a",
        memory_key="idea",
        memory_type="preference",
        user_id="-",
        session_id="-",
        pinned=False,
        expires_at=None,
        value="Pin exact versions",
        confidence=1,
        version=1,
        created_at=datetime(2026, 9, 1),
        memory_id="11111111-1111-1111-1111-111111111111",
        tags=assistant,
    )
    assert past_time_list._matches(listing(), None, row)
    assert not past_time_list._matches(listing(), None, row.model_copy(update={"pinned": True}))
    assert past_time_list._cursor_scope(listing()) != past_time_list._cursor_scope(
        listing().model_copy(update={"undecided_only": False})
    )


def test_a_list_without_undecided_only_binds_its_cursor_as_before() -> None:
    """Fails when a past-time list that does not set `undecided_only` digests its filters
    otherwise than a build without the field: during a rolling upgrade its cursor would
    then be refused by the other build. Setting the flag changes the digest."""
    import hashlib

    from server.memory.app import past_time_list

    before = {
        "prefix": "",
        "memory_type": "",
        "tags": [],
        "tags_every": False,
        "source_trace": "",
        "pinned_only": False,
        "conflicted_only": False,
        "include_duplicates": False,
        "include_superseded": False,
        "include_proposed": False,
        "stated_dates_only": False,
    }
    digest = hashlib.sha256(
        json.dumps(before, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    request = MemoryListInput(org="o", namespace="n", agent="a", as_of=datetime(2026, 9, 1))
    assert past_time_list._cursor_scope(request)[-1] == digest
    flagged = request.model_copy(update={"undecided_only": True})
    assert past_time_list._cursor_scope(flagged)[-1] != digest


def _no_rows_count(ch: Any) -> Any:
    async def query_one(sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        ch.calls.append((sql, params or {}))
        return {"n": 0}

    return query_one
