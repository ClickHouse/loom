"""Published skills whose cited evidence changed, was superseded, expired, deleted, set
aside, contradicted, upstream changed or labelled out of date carry
`published_evidence_changed` in `skill.usage`, print per-entry states in
`loom skill show --evidence`, and appear on the writers' worklist.

Each test says in its docstring which defect fails it.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from loom import cli

from server.auth.jwt import AuthInfo
from server.identity.api.models_skills import (
    SkillDecideInput,
    SkillEvidence,
    SkillGetInput,
    SkillUsageInput,
)
from server.identity.app import skill_evidence, skill_save, skill_usage, skill_worklist, skills
from server.identity.app.skill_decide import handle_skill_decide
from server.identity.app.skill_save import handle_skill_save
from server.identity.domain import skill_usage as usage
from server.memory.app import code_state, event_ref_reads, id_liveness, upstream
from server.memory.app.code_link_reads import head_of
from server.memory.app.code_state import CodeStateOut
from server.memory.domain.event_refs import EventFlag
from server.memory.domain.worklist import SKILL_EVIDENCE_CHANGED, Caller
from server.memory.store import code_links
from server.memory.store import reads as memory_reads
from server.memory.store import user_corrections as user_corrections_store
from server.memory.store.rows import MemoryRow
from tests.unit import skill_cli_server, skill_store
from tests.unit.principals import NAMESPACE, ORG, acting_as, principal
from tests.unit.skill_cli_server import Server as _CliServer
from tests.unit.skill_cli_server import wired
from tests.unit.skill_store import Skills, folder, save_input

NAME = "deploy-notes"
NOTES = "journal"
VAULT = "vault"
ALICE = principal(
    "writer",
    subject="alice@example.com",
    service_account=False,
    namespaces=(NAMESPACE, NOTES, VAULT),
)
BOB = principal(
    "admin", subject="bob@example.com", service_account=False, namespaces=(NAMESPACE, NOTES)
)
CAROL = principal("writer", subject="carol@example.com", service_account=False)
VIEWER = principal("viewer", subject="vera@example.com", service_account=False)
RUN_ID = "run-2f4d8f0c"
MEM_1 = "0b0e7a52-3c1d-4f6e-9a57-2f4d8f0c6a11"
MEM_2 = "1b0e7a52-3c1d-4f6e-9a57-2f4d8f0c6a22"
VAULT_ID = "7c1d9e3a-5b2f-4a8c-8e61-9d0f3b7a2c44"
NOW = datetime(2030, 3, 1, 12, 0, 0)


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch) -> Skills:
    monkeypatch.setattr(skill_usage, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(skill_save, "naive_utc_now_seconds", lambda: NOW)
    store = skill_store.install(monkeypatch)
    store.weak_reads = True
    store.runs.add((NOTES, RUN_ID))
    store.memories |= {(NOTES, MEM_1), (NOTES, MEM_2), (VAULT, VAULT_ID)}
    return store


def _memory(id: str = MEM_1, namespace: str = NOTES) -> SkillEvidence:
    return SkillEvidence(kind="memory", namespace=namespace, id=id)


def _run(id: str = RUN_ID, namespace: str = NOTES) -> SkillEvidence:
    return SkillEvidence(kind="run", namespace=namespace, id=id)


async def _publish_skill(
    evidence: list[SkillEvidence], *, name: str = NAME, body: str = "Deploy steps."
) -> str:
    with acting_as(ALICE):
        saved = await handle_skill_save(
            save_input(folder(name=name, body=body), 0, evidence=evidence)
        )
    assert saved.written, saved
    with acting_as(BOB):
        decided = await handle_skill_decide(
            SkillDecideInput(
                org=ORG,
                namespace=NAMESPACE,
                name=name,
                decision="publish",
                revision=saved.revision,
                approved_sha256=saved.content_sha256,
            )
        )
    assert decided.state == "published"
    return saved.content_sha256


async def _report(auth: AuthInfo | None = ALICE) -> dict[str, Any]:
    with acting_as(auth):
        out = await skill_usage.handle_skill_usage(SkillUsageInput(org=ORG, namespace=NAMESPACE))
    return out.model_dump()


# ------------------------------------------------------------------ real memory_states logic


def _row(
    mid: str,
    *,
    namespace: str = NOTES,
    status: str = "active",
    expires_at: datetime | None = None,
    valid_to: datetime | None = None,
    tags: list[str] | None = None,
    memory_type: str = "semantic",
    tombstoned_at: datetime | None = None,
    redacted_at: datetime | None = None,
    key: str = "deploy/rule",
    sha: str = "a" * 64,
    confirmed_at: datetime | None = None,
    verified_by: str = "",
    verified_sha256: str = "",
    verified_at: datetime | None = None,
) -> MemoryRow:
    return MemoryRow(
        org=ORG,
        namespace=namespace,
        agent="default",
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_id=mid,
        value="Rule text",
        value_json="",
        memory_type=memory_type,
        status=status,
        confidence=1.0,
        pinned=False,
        created_at=NOW,
        tags=tags or [],
        files=[],
        content_sha256=sha,
        expires_at=expires_at,
        valid_to=valid_to,
        tombstoned_at=tombstoned_at,
        redacted_at=redacted_at,
        confirmed_at=confirmed_at,
        verified_by=verified_by,
        verified_sha256=verified_sha256,
        verified_at=verified_at,
        version=1_000_000,
    )


async def test_memory_states_classifies_every_changed_condition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `skill_evidence.memory_states` fails to classify superseded, expired,
    deleted/gone, set aside, conflicted/user-contradicted, upstream changed, stale code
    link, or out-of-date merged PR memories."""
    m_ok = str(uuid.UUID(int=1))
    m_sup = str(uuid.UUID(int=2))
    m_exp = str(uuid.UUID(int=3))
    m_gone = str(uuid.UUID(int=4))
    m_aside = str(uuid.UUID(int=5))
    m_conf = str(uuid.UUID(int=6))
    m_user_c = str(uuid.UUID(int=7))
    m_up = str(uuid.UUID(int=8))
    m_code = str(uuid.UUID(int=9))
    m_pr = str(uuid.UUID(int=10))
    m_merged_old = str(uuid.UUID(int=11))
    m_merged_sum = str(uuid.UUID(int=12))

    rows_by_id = {
        m_ok: _row(m_ok, key="k-ok"),
        m_sup: _row(m_sup, key="k-sup", status="superseded"),
        m_exp: _row(m_exp, key="k-exp", expires_at=datetime(2020, 1, 1)),
        m_aside: _row(m_aside, key="k-aside", tags=["set-aside:scope"]),
        m_conf: _row(m_conf, key="k-conf", status="conflicted"),
        m_user_c: _row(m_user_c, key="k-userc", sha="b" * 64),
        m_up: _row(m_up, key="k-up"),
        m_code: _row(m_code, key="k-code"),
        m_pr: _row(m_pr, key="k-pr"),
        m_merged_sum: _row(m_merged_sum, key="k-sum", status="superseded"),
    }

    async def fake_resolve(
        org: str, pairs: Any, *, strong: bool
    ) -> dict[tuple[str, str], tuple[str, str] | None]:
        out: dict[tuple[str, str], tuple[str, str] | None] = {}
        for pair in pairs:
            if pair[1] == m_gone:
                out[pair] = None
            elif pair[1] == m_merged_old:
                out[pair] = (NOTES, m_merged_sum)
            else:
                out[pair] = pair
        return out

    async def fake_heads(
        org: str, ns: str, ids: Any, *, strong: bool = False, live_first: bool = False
    ) -> dict[str, MemoryRow]:
        if ns == VAULT:
            return {mid: _row(mid, namespace=VAULT) for mid in ids}
        return {mid: rows_by_id[mid] for mid in ids if mid in rows_by_id}

    async def fake_contradicted(org: str, ns: str) -> list[dict[str, Any]]:
        return [
            {
                "memory_key": "k-userc",
                "memory_sha256": "b" * 64,
                "author": "alice@example.com",
                "last_at": NOW,
                "first_at": NOW,
            },
            {
                "memory_key": "k-userc",
                "memory_sha256": "b" * 64,
                "author": "bob@example.com",
                "last_at": NOW,
                "first_at": NOW,
            },
        ]

    async def fake_upstream(
        org: str, refs: Any, *, scope: Any, op: str = ""
    ) -> dict[upstream.RowRef, upstream.RowNotes]:
        return {ref: upstream.RowNotes("changed") for ref in refs if ref.memory_key == "k-up"}

    async def fake_code(op: str, org: str, rows: Any) -> dict[Any, CodeStateOut]:
        # by where each row is stored: the copy restored into the vault keeps the id
        return {
            code_links.stored_at(head_of(row)): CodeStateOut("changed", "deadbeef", (), (), ())
            for row in rows
            if row.namespace == NOTES and row.memory_id == m_code
        }

    async def fake_events(org: str, rows: Any) -> list[EventFlag | None]:
        flag = EventFlag(
            kind="pr",
            ref="42",
            state="merged",
            state_reason="",
            at=NOW,
            cue="pending",
            writer="",
        )
        return [flag if r["memory_id"] == m_pr else None for r in rows]

    monkeypatch.setattr(id_liveness, "resolve_live", fake_resolve)
    monkeypatch.setattr(memory_reads, "heads_by_ids", fake_heads)
    monkeypatch.setattr(user_corrections_store, "contradicted", fake_contradicted)
    monkeypatch.setattr(upstream, "notes_for_rows", fake_upstream)
    monkeypatch.setattr(code_state, "read_states", fake_code)
    monkeypatch.setattr(event_ref_reads, "guidance_event_flags", fake_events)

    asked = [
        (NOTES, m)
        for m in (
            m_ok,
            m_sup,
            m_exp,
            m_gone,
            m_aside,
            m_conf,
            m_user_c,
            m_up,
            m_code,
            m_pr,
            m_merged_old,
        )
    ]
    # Restoring a snapshot preserves the id. Only the original has a stale code link.
    asked.append((VAULT, m_code))
    got = await skill_evidence.memory_states(ORG, asked, strong=False)
    assert got == {
        (NOTES, m_ok): skill_evidence.AVAILABLE,
        (NOTES, m_sup): skill_evidence.SUPERSEDED,
        (NOTES, m_exp): skill_evidence.EXPIRED,
        (NOTES, m_gone): skill_evidence.GONE,
        (NOTES, m_aside): skill_evidence.SET_ASIDE,
        (NOTES, m_conf): skill_evidence.CONTRADICTED,
        (NOTES, m_user_c): skill_evidence.CONTRADICTED,
        (NOTES, m_up): skill_evidence.UPSTREAM_CHANGED,
        (NOTES, m_code): skill_evidence.OUT_OF_DATE,
        (VAULT, m_code): skill_evidence.AVAILABLE,
        (NOTES, m_pr): skill_evidence.OUT_OF_DATE,
        (NOTES, m_merged_old): skill_evidence.SUPERSEDED,
    }


async def test_event_check_clears_after_confirmation_and_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails if `evidence_states._event_row_dict` drops `confirmed_at` or `verified_by`,
    causing a memory waiting on a merged PR to remain flagged `out_of_date` after someone
    confirms it or verifies the same text."""
    from datetime import UTC, timedelta

    from server.memory.app import code_link_reads, evidence_states
    from server.memory.domain.event_refs import ItemState, marks

    opened_at = (NOW - timedelta(days=3)).replace(tzinfo=UTC)
    written_at = NOW - timedelta(days=2)
    merged_at = (NOW - timedelta(days=1)).replace(tzinfo=UTC)
    cleared_at = NOW
    sha = "a" * 64
    inputs_hash = "h" * 64

    m_unconfirmed = str(uuid.UUID(int=101))
    m_confirmed = str(uuid.UUID(int=102))
    m_verified = str(uuid.UUID(int=103))
    m_stale_verified = str(uuid.UUID(int=104))

    rows_by_id = {
        m_unconfirmed: _row(m_unconfirmed, key="k-unconf", sha=sha),
        m_confirmed: _row(m_confirmed, key="k-conf", sha=sha, confirmed_at=cleared_at),
        m_verified: _row(
            m_verified,
            key="k-ver",
            sha=sha,
            verified_by="alice@example.com",
            verified_sha256=sha,
            verified_at=cleared_at,
        ),
        m_stale_verified: _row(
            m_stale_verified,
            key="k-stale-ver",
            sha=sha,
            verified_by="alice@example.com",
            verified_sha256="f" * 64,
            verified_at=cleared_at,
        ),
    }

    item = ItemState(
        kind="pr", state="merged", state_reason="", opened_at=opened_at, event_at=merged_at
    )
    refs = [
        {
            "namespace": NOTES,
            "memory_id": mid,
            "code_namespace": "code/app",
            "ref": "42",
            "cue": "until",
            "inputs_hash": inputs_hash,
            "written_at": written_at,
        }
        for mid in rows_by_id
    ]

    # Direct check: `_event_row_dict` must match `code_link_reads.head_of` under `event_refs.marks`.
    expected_marked = {
        m_unconfirmed: True,
        m_confirmed: False,
        m_verified: False,
        m_stale_verified: True,
    }
    for ref in refs:
        mid = ref["memory_id"]
        row = rows_by_id[mid]
        assert (
            marks(ref, item, evidence_states._event_row_dict(row), inputs_hash)
            is expected_marked[mid]
        )
        assert marks(ref, item, code_link_reads.head_of(row), inputs_hash) is expected_marked[mid]

    async def fake_resolve(
        org: str, pairs: Any, *, strong: bool
    ) -> dict[tuple[str, str], tuple[str, str] | None]:
        return {pair: pair for pair in pairs}

    async def fake_heads(
        org: str, ns: str, ids: Any, *, strong: bool = False, live_first: bool = False
    ) -> dict[str, MemoryRow]:
        if ns == VAULT:
            return {mid: _row(mid, namespace=VAULT) for mid in ids}
        return {mid: rows_by_id[mid] for mid in ids if mid in rows_by_id}

    async def fake_empty_contradicted(org: str, ns: str) -> list[dict[str, Any]]:
        return []

    async def fake_empty_upstream(
        org: str, refs_arg: Any, *, scope: Any, op: str = ""
    ) -> dict[Any, Any]:
        return {}

    async def fake_empty_code(op: str, org: str, rows_arg: Any) -> dict[str, CodeStateOut]:
        return {}

    def fake_candidates(
        org: str, rows_arg: Any, _states: Any
    ) -> dict[int, tuple[str, str, str, str]]:
        return {
            i: (str(r["memory_id"]), str(r["namespace"]), "code/app", inputs_hash)
            for i, r in enumerate(rows_arg)
        }

    async def fake_cued(org: str, memories: Any) -> list[dict[str, Any]]:
        wanted = {mid for ns, mid in memories if ns == NOTES}
        return [r for r in refs if r["memory_id"] in wanted]

    async def fake_readable(org: str, namespaces: Any) -> set[str]:
        return set(namespaces)

    async def fake_item_states(org: str, refs_arg: Any) -> dict[tuple[str, str], ItemState]:
        return {(str(r["code_namespace"]), str(r["ref"])): item for r in refs_arg}

    monkeypatch.setattr(id_liveness, "resolve_live", fake_resolve)
    monkeypatch.setattr(memory_reads, "heads_by_ids", fake_heads)
    monkeypatch.setattr(user_corrections_store, "contradicted", fake_empty_contradicted)
    monkeypatch.setattr(upstream, "notes_for_rows", fake_empty_upstream)
    monkeypatch.setattr(code_state, "read_states", fake_empty_code)
    monkeypatch.setattr(event_ref_reads, "guidance_candidates", fake_candidates)
    monkeypatch.setattr(event_ref_reads.store, "cued_for_memories", fake_cued)
    monkeypatch.setattr(event_ref_reads, "readable_namespaces", fake_readable)
    monkeypatch.setattr(event_ref_reads, "item_states_of", fake_item_states)

    asked = [(NOTES, mid) for mid in (m_unconfirmed, m_confirmed, m_verified, m_stale_verified)]
    # The copy has no PR reference of its own.
    asked.append((VAULT, m_unconfirmed))
    got = await skill_evidence.memory_states(ORG, asked, strong=False)
    assert got == {
        (NOTES, m_unconfirmed): skill_evidence.OUT_OF_DATE,
        (VAULT, m_unconfirmed): skill_evidence.AVAILABLE,
        (NOTES, m_confirmed): skill_evidence.AVAILABLE,
        (NOTES, m_verified): skill_evidence.AVAILABLE,
        (NOTES, m_stale_verified): skill_evidence.OUT_OF_DATE,
    }


# ------------------------------------------------------------------ skill.usage acceptance


@pytest.mark.parametrize(
    ("change_kind", "setup_change"),
    [
        ("superseded", lambda s: s.memory_states.__setitem__((NOTES, MEM_1), "superseded")),
        ("deleted", lambda s: s.memories.discard((NOTES, MEM_1))),
        ("expired", lambda s: s.memory_states.__setitem__((NOTES, MEM_1), "expired")),
        ("out_of_date_pr", lambda s: s.memory_states.__setitem__((NOTES, MEM_1), "out_of_date")),
        ("set_aside", lambda s: s.memory_states.__setitem__((NOTES, MEM_1), "set_aside")),
        ("contradicted", lambda s: s.memory_states.__setitem__((NOTES, MEM_1), "contradicted")),
        (
            "upstream_changed",
            lambda s: s.memory_states.__setitem__((NOTES, MEM_1), "upstream_changed"),
        ),
        ("run_gone", lambda s: s.runs.discard((NOTES, RUN_ID))),
    ],
)
async def test_published_skill_flagged_when_cited_evidence_changes(
    store: Skills, change_kind: str, setup_change: Any
) -> None:
    """Fails when a published skill whose cited memory or run changes after publish does
    not carry `published_evidence_changed` in `skill.usage`, or unpublishes the skill."""
    await _publish_skill([_run(), _memory(MEM_1)])
    before = await _report(ALICE)
    assert before["skills"][0]["stale"] == []
    assert before["skills"][0]["published_evidence_changed_count"] == 0

    setup_change(store)

    after = await _report(ALICE)
    skill = after["skills"][0]
    assert skill["published_revision"] == 1, "signal must not unpublish the served revision"
    assert skill["stale"] == [usage.PUBLISHED_EVIDENCE_CHANGED], change_kind
    assert skill["published_evidence_changed_count"] == 1
    expected_pos = [1] if change_kind == "run_gone" else [2]
    assert skill["published_evidence_changed_positions"] == expected_pos
    assert f"entry {expected_pos[0]}" in skill["statement"]
    assert NOTES not in skill["statement"] and MEM_1 not in skill["statement"]


async def test_caller_without_viewer_on_cited_namespace_sees_code_and_count_only(
    store: Skills,
) -> None:
    """Fails when a caller without `viewer` on a cited namespace misses the stale code
    or count, or sees a cited namespace, id, or withheld position anywhere in the reply."""
    await _publish_skill([_memory(VAULT_ID, VAULT), _memory(MEM_1, NOTES)])
    store.memory_states[(VAULT, VAULT_ID)] = "superseded"
    store.memory_states[(NOTES, MEM_1)] = "expired"

    # CAROL has no grant on VAULT or NOTES: sees code and count (2), no positions, no names/ids.
    carol_out = await _report(CAROL)
    carol_skill = carol_out["skills"][0]
    assert carol_skill["stale"] == [usage.PUBLISHED_EVIDENCE_CHANGED]
    assert carol_skill["published_evidence_changed_count"] == 2
    assert carol_skill["published_evidence_changed_positions"] == []
    carol_json = json.dumps(carol_out, default=str)
    for secret in (VAULT, VAULT_ID, NOTES, MEM_1):
        assert secret not in carol_json
    assert "2 evidence entries" in carol_skill["statement"]

    # BOB reads NOTES but not VAULT: sees position 2 and count 2, never position 1 / VAULT.
    bob_out = await _report(BOB)
    bob_skill = bob_out["skills"][0]
    assert bob_skill["stale"] == [usage.PUBLISHED_EVIDENCE_CHANGED]
    assert bob_skill["published_evidence_changed_count"] == 2
    assert bob_skill["published_evidence_changed_positions"] == [2]
    assert "entry 2; 1 more in namespaces this token cannot read" in bob_skill["statement"]
    bob_json = json.dumps(bob_out, default=str)
    assert VAULT not in bob_json and VAULT_ID not in bob_json

    # A plain viewer of NAMESPACE (no grant on VAULT/NOTES) also sees code and count only.
    viewer_out = await _report(VIEWER)
    viewer_skill = viewer_out["skills"][0]
    assert viewer_skill["stale"] == [usage.PUBLISHED_EVIDENCE_CHANGED]
    assert viewer_skill["published_evidence_changed_count"] == 2
    assert viewer_skill["published_evidence_changed_positions"] == []


async def test_draft_evidence_gone_behaves_as_today(store: Skills) -> None:
    """Fails when `draft_evidence_gone` starts flagging superseded/expired memories or
    stops flagging deleted memories."""
    with acting_as(ALICE):
        saved = await handle_skill_save(save_input(folder(), 0, evidence=[_memory(MEM_1)]))
    assert saved.written
    # Superseded/expired memory on an open draft does NOT trigger `draft_evidence_gone`.
    store.memory_states[(NOTES, MEM_1)] = "superseded"
    out = await _report(ALICE)
    assert out["skills"][0]["stale"] == []

    # Deleted memory on an open draft DOES trigger `draft_evidence_gone`.
    store.memories.discard((NOTES, MEM_1))
    out_gone = await _report(ALICE)
    assert out_gone["skills"][0]["stale"] == [usage.DRAFT_EVIDENCE_GONE]


async def test_published_entries_count_toward_per_report_evidence_cap(store: Skills) -> None:
    """Fails when published entries do not share `EVIDENCE_CHECKS_MAX` with drafts or
    when the report statement omits unchecked published skills or drafts."""
    # 15 published skills (50 entries each = 750) + 10 open drafts (50 entries each = 500).
    # Total 1,250 > 1,000 cap: all 15 published checked (750), 5 drafts checked (250),
    # 5 drafts unchecked.
    for i in range(15):
        entries = [
            {"kind": "memory", "namespace": NOTES, "id": str(uuid.UUID(int=10_000 + i * 100 + j))}
            for j in range(50)
        ]
        for e in entries:
            store.memories.add((NOTES, e["id"]))
        sha = uuid.uuid5(uuid.NAMESPACE_OID, f"pub-{i}").hex * 2
        origin = json.dumps({"evidence": entries})
        store.add(f"pub-{i:02d}", 1, "save", 1, sha, origin=origin, at=NOW - timedelta(days=2))
        store.add(f"pub-{i:02d}", 2, "publish", 1, sha, at=NOW - timedelta(days=1))

    for i in range(10):
        entries = [
            {"kind": "memory", "namespace": NOTES, "id": str(uuid.UUID(int=20_000 + i * 100 + j))}
            for j in range(50)
        ]
        for e in entries:
            store.memories.add((NOTES, e["id"]))
        sha = uuid.uuid5(uuid.NAMESPACE_OID, f"draft-{i}").hex * 2
        store.add(
            f"draft-{i:02d}", 1, "save", 1, sha, origin=json.dumps({"evidence": entries}), at=NOW
        )

    # Mark one published skill under the cap stale.
    store.memory_states[(NOTES, str(uuid.UUID(int=10_000 + 3 * 100)))] = "superseded"

    out = await _report(ALICE)
    by_name = {s["name"]: s["stale"] for s in out["skills"]}
    assert by_name["pub-03"] == [usage.PUBLISHED_EVIDENCE_CHANGED]
    assert "5 drafts were not checked for evidence that is gone" in out["statement"]
    checked_total = sum(len(batch) for batch in store.memories_asked)
    assert checked_total == usage.EVIDENCE_CHECKS_MAX == 1_000

    # Now add 10 more published skills (25 * 50 = 1,250 > 1,000): 5 published unchecked,
    # 10 drafts unchecked.
    store.memories_asked.clear()
    for i in range(15, 25):
        entries = [
            {"kind": "memory", "namespace": NOTES, "id": str(uuid.UUID(int=10_000 + i * 100 + j))}
            for j in range(50)
        ]
        for e in entries:
            store.memories.add((NOTES, e["id"]))
        sha = uuid.uuid5(uuid.NAMESPACE_OID, f"pub-{i}").hex * 2
        origin = json.dumps({"evidence": entries})
        store.add(f"pub-{i:02d}", 1, "save", 1, sha, origin=origin, at=NOW - timedelta(days=2))
        store.add(f"pub-{i:02d}", 2, "publish", 1, sha, at=NOW - timedelta(days=1))

    out2 = await _report(ALICE)
    assert "5 published skills were not checked for changed evidence" in out2["statement"]
    assert "10 drafts were not checked for evidence that is gone" in out2["statement"]
    assert sum(len(batch) for batch in store.memories_asked) == usage.EVIDENCE_CHECKS_MAX


# ------------------------------------------------------------------ skill.get & loom skill show


def test_show_with_evidence_prints_per_entry_states(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when `loom skill show --evidence` prints only available/gone instead of
    per-entry states (`available`, `superseded`, `expired`, `out of date`, `gone`)."""
    server: _CliServer = wired(monkeypatch, tmp_path)
    # Give the CLI caller (`ALICE`) access to `NOTES`.
    monkeypatch.setattr(
        skill_cli_server,
        "ALICE",
        principal(
            "writer",
            org="dev",
            subject="alice@example.com",
            service_account=False,
            namespaces=("team", NOTES),
        ),
    )
    m_avail = str(uuid.UUID(int=101))
    m_sup = str(uuid.UUID(int=102))
    m_exp = str(uuid.UUID(int=103))
    m_ood = str(uuid.UUID(int=104))
    m_gone = str(uuid.UUID(int=105))
    server.store.memories |= {(NOTES, m_avail), (NOTES, m_sup), (NOTES, m_exp), (NOTES, m_ood)}
    server.store.memory_states[(NOTES, m_sup)] = "superseded"
    server.store.memory_states[(NOTES, m_exp)] = "expired"
    server.store.memory_states[(NOTES, m_ood)] = "out_of_date"
    origin = json.dumps(
        {
            "evidence": [
                {"kind": "memory", "namespace": NOTES, "id": m}
                for m in (m_avail, m_sup, m_exp, m_ood, m_gone)
            ]
        }
    )
    sha = "e" * 64
    server.store.add(
        NAME,
        1,
        "save",
        1,
        sha,
        org="dev",
        namespace="team",
        origin=origin,
        content="---\nname: deploy-notes\ndescription: Deploy steps.\n---\n\nRun.\n",
    )
    server.store.add(NAME, 2, "publish", 1, sha, org="dev", namespace="team")

    assert cli.main(["skill", "show", f"team/{NAME}", "--evidence"]) == 0
    printed = capsys.readouterr().out
    assert f"1. memory {NOTES} {m_avail}  available" in printed
    assert f"2. memory {NOTES} {m_sup}  superseded" in printed
    assert f"3. memory {NOTES} {m_exp}  expired" in printed
    assert f"4. memory {NOTES} {m_ood}  out of date" in printed
    assert f"5. memory {NOTES} {m_gone}  gone" in printed


async def test_get_with_evidence_exposes_per_entry_states(store: Skills) -> None:
    """Fails when `skill.get(include_evidence=True)` omits per-entry `state` or changes
    `available` semantics."""
    m_avail = str(uuid.UUID(int=201))
    m_sup = str(uuid.UUID(int=202))
    m_exp = str(uuid.UUID(int=203))
    m_ood = str(uuid.UUID(int=204))
    m_gone = str(uuid.UUID(int=205))
    store.memories |= {(NOTES, m_avail), (NOTES, m_sup), (NOTES, m_exp), (NOTES, m_ood)}
    store.memory_states[(NOTES, m_sup)] = "superseded"
    store.memory_states[(NOTES, m_exp)] = "expired"
    store.memory_states[(NOTES, m_ood)] = "out_of_date"
    origin = json.dumps(
        {
            "evidence": [
                {"kind": "memory", "namespace": NOTES, "id": m}
                for m in (m_avail, m_sup, m_exp, m_ood, m_gone)
            ]
        }
    )
    sha = "e" * 64
    store.add(
        NAME,
        1,
        "save",
        1,
        sha,
        origin=origin,
        content="---\nname: deploy-notes\ndescription: Deploy steps.\n---\n\nRun.\n",
    )
    store.add(NAME, 2, "publish", 1, sha)

    with acting_as(ALICE):
        got = await skills.handle_skill_get(
            SkillGetInput(org=ORG, namespace=NAMESPACE, name=NAME, include_evidence=True)
        )
    assert [(e.position, e.available, e.state) for e in got.evidence] == [
        (1, True, "available"),
        (2, True, "superseded"),
        (3, True, "expired"),
        (4, True, "out_of_date"),
        (5, False, "gone"),
    ]


# ------------------------------------------------------------------ writers' worklist


async def test_worklist_lists_published_skills_with_changed_evidence(store: Skills) -> None:
    """Fails when a published skill with changed evidence is missing from the writers'
    worklist, carries cited namespace/id details, or includes healthy or draft-only skills."""
    await _publish_skill([_memory(VAULT_ID, VAULT)], name="stale-skill")
    await _publish_skill([_memory(MEM_1, NOTES)], name="fresh-skill")
    with acting_as(ALICE):
        await handle_skill_save(
            save_input(folder(name="draft-only"), 0, evidence=[_memory(MEM_2, NOTES)])
        )
    store.memory_states[(VAULT, VAULT_ID)] = "superseded"
    store.memory_states[(NOTES, MEM_2)] = "expired"

    total, capped, entries = await skill_worklist.stale_published_skills(
        ORG, NAMESPACE, limit=50, caller=Caller("writer", "carol@example.com")
    )
    assert (total, capped) == (1, False)
    (entry,) = entries
    assert (entry.kind, entry.target_kind, entry.target_key, entry.ref, entry.revision) == (
        SKILL_EVIDENCE_CHANGED,
        "skill",
        "stale-skill",
        "stale-skill",
        1,
    )
    dumped = str(entry)
    assert VAULT not in dumped and VAULT_ID not in dumped
