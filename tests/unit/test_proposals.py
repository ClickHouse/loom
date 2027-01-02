"""Proposals are served only when asked, never retire or flag
an established fact, are rejected on failed graded runs only under an
owner-set `auto` policy, and need a reviewer unless a team rule
authorizes publication of an eligible copy."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from server.core import label_scope
from server.core.hashing import sha256_value
from server.core.label_scope import LabelScope
from server.memory.app import proposals as p
from server.memory.domain import proposal_policy as pp
from server.memory.domain import temporal_sql as ts
from tests.unit.memory_store import heads_from
from tests.unit.principals import principal
from tests.unit.proposal_caller import decide_as_caller, own_namespace
from tests.unit.proposal_history import no_text_history

_HASH = sha256_value("candidate fact")


def test_served_statuses_admit_proposed_only_when_asked() -> None:
    assert "proposed" not in ts.served_statuses()
    assert "proposed" not in ts.served_statuses(include_duplicates=True, include_superseded=True)
    assert ts.served_statuses(include_proposed=True)[-1] == "proposed"
    assert "'proposed'" in ts.served_status_sql(include_proposed=True)
    assert "'proposed'" not in ts.served_status_sql()


def test_policy_parses_defaults_and_never_turns_auto_on_by_accident() -> None:
    assert pp.parse_policy("") == pp.ProposalPolicy()
    assert pp.parse_policy("{not json").mode == "manual"
    assert (
        pp.parse_policy('{"mode": "auto", "min_passes": 0}').mode == "manual"
    )  # invalid → default
    auto = pp.parse_policy('{"mode": "auto", "min_passes": 3, "reject_after_fails": 2}')
    assert (auto.mode, auto.min_passes, auto.reject_after_fails) == ("auto", 3, 2)
    assert pp.serialize_policy(pp.ProposalPolicy()) == ""
    assert pp.parse_policy(pp.serialize_policy(auto)) == auto


@pytest.mark.parametrize(
    ("passes", "fails", "want"),
    [
        (0, 0, None),
        (1, 0, None),
        (2, 0, "accept"),
        (5, 1, None),
        (2, 2, "reject"),
        (9, 2, "reject"),
    ],
)
def test_policy_verdict_checks_rejection_first(passes: int, fails: int, want: str | None) -> None:
    policy = pp.ProposalPolicy(mode="auto", min_passes=2, max_fails=0, reject_after_fails=2)
    assert p.policy_verdict(policy, p.GradedCounts(passes=passes, fails=fails)) == want


def test_graded_counts_statement_counts_graded_runs_by_relied_on_key() -> None:
    sql = p._GRADED_COUNTS_SQL
    assert "ARRAY JOIN memories_used AS key" in sql
    assert "grade IN ('pass', 'fail')" in sql and "FROM loom.agent_runs FINAL" in sql


def _proposal_row(key: str, status: str, conflict_with: list[str] | None = None) -> Any:
    from tests.unit.test_memory_verify import _row

    return _row(
        memory_key=key,
        status=status,
        conflict_with=conflict_with or [],
        namespace="n",
        agent="a",
        memory_id=f"id-{key}",
        content_sha256=_HASH,
        value="candidate fact",
        version=1,
        actor="process:author",
    )


class _CH:
    async def query_all(self, *args, **kwargs):
        return []

    def __init__(self) -> None:
        self.inserts: list[list[dict[str, Any]]] = []

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        assert table == "loom.memory"
        self.inserts.append(rows)


@pytest.fixture()
def repo(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from server.auth import aliases, authz, context
    from server.memory import store as memory_repo
    from server.observability import audit

    async def admits(*args: Any, **kwargs: Any) -> bool:
        return True

    async def subjects(*args: Any, **kwargs: Any) -> list[str]:
        return ["t"]

    monkeypatch.setattr(
        context, "current_auth", lambda: principal(subject="t", service_account=False)
    )
    monkeypatch.setattr(authz.CachedGate, "admits", admits)
    monkeypatch.setattr(aliases, "read_aliases", subjects)
    own_namespace(monkeypatch, False)

    rows = {
        "p1": _proposal_row("p1", "proposed"),
        "p2": _proposal_row("p2", "proposed", conflict_with=["id-fact"]),
        "fact": _proposal_row("fact", "active"),
    }
    seen: dict[str, Any] = {
        "mirror": [],
        "audit": [],
        "subjects": [],
        "flagged": [],
        "announced": [],
    }

    async def _many(
        ident: Any, keys: list[str], *, ch: Any = None, strong: bool = False, scope: Any = None
    ) -> list[Any]:
        assert strong and ident.agent == "*"
        return [rows[k] for k in keys if k in rows]

    async def _pending(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        return [
            {"memory_key": k, "memory_id": rows[k].memory_id, "content_sha256": _HASH}
            for k in keys
            if k in rows and rows[k].status == "proposed"
        ]

    async def _whole(org: str, namespace: str, heads: list[Any], **_: Any) -> dict[str, Any]:
        return {h["memory_id"]: rows[h["memory_key"]] for h in heads}

    async def _heads(keys: Any, **kwargs: Any) -> dict[Any, Any]:
        from server.memory.store.rows import identity_key

        return {identity_key(row): row for row in rows.values() if identity_key(row) in keys}

    monkeypatch.setattr("server.memory.store.write_fence.memory_rows_by_identity_keys", _heads)

    async def _mirror(batch: list[dict[str, Any]], *, ch: Any = None, **_: Any) -> int:
        seen["mirror"].extend(batch)
        return len(batch)

    async def _emit(event_type: str, *, subjects: list[dict[str, Any]], **kw: Any) -> None:
        seen["audit"].extend((event_type, kw["actor"], s["memory_key"]) for s in subjects)
        seen["subjects"].extend(subjects)

    async def _flag(
        org: str, ids: list[str], update: Any, *, namespace: str | None = None, **_: Any
    ) -> int:
        seen["flagged"].append((ids, update(_proposal_row("fact", "active"))))
        return len(ids)

    async def _by_ids(org: str, namespace: str, ids: list[str], **_: Any) -> dict[str, Any]:
        by_id = {row.memory_id: row for row in rows.values()}
        return {i: by_id[i] for i in ids if i in by_id}

    async def _readable(org: str, namespace: str, ids: list[str], **_: Any) -> dict[str, Any]:
        label = await label_scope.scope(org, [namespace])
        heads = await _by_ids(org, namespace, ids)
        return {i: h for i, h in heads.items() if label_scope.admits(h, label)}

    monkeypatch.setattr(memory_repo, "get_many_by_keys", _many)
    monkeypatch.setattr(memory_repo, "heads_by_ids", _readable)
    monkeypatch.setattr(memory_repo, "own_heads_by_ids", _readable)
    monkeypatch.setattr(memory_repo, "heads_by_ids_for_write", _by_ids)
    monkeypatch.setattr(memory_repo, "pending_heads_by_keys", _pending)
    monkeypatch.setattr(memory_repo, "whole_rows", _whole)
    monkeypatch.setattr(memory_repo, "mirror_status_to_embeddings", _mirror)
    monkeypatch.setattr(memory_repo, "write_versions_by_ids", _flag)

    async def _announce(changes: Any) -> None:
        seen["announced"].extend((event, row["memory_key"]) for event, row in changes)

    monkeypatch.setattr(audit, "emit_many", _emit)
    monkeypatch.setattr(p.webhooks, "announce", _announce)
    seen["rows"] = rows
    return seen


@pytest.mark.parametrize("authenticated", [False, True])
def test_a_proposal_cannot_be_accepted_without_a_human_principal(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch, authenticated: bool
) -> None:
    from server.auth import context

    auth = principal(subject="author") if authenticated else None
    monkeypatch.setattr(context, "current_auth", lambda: auth)
    ch = _CH()
    with pytest.raises(HTTPException) as failure:
        asyncio.run(decide_as_caller("o", "n", ["p1"], "accept", actor="process:author", ch=ch))
    assert failure.value.status_code == 403
    assert ch.inserts == []
    assert repo["announced"] == []


def test_a_human_cannot_accept_their_own_proposal(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import authz, context

    async def admits(*args: Any, **kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(
        context, "current_auth", lambda: principal(subject="t", service_account=False)
    )
    monkeypatch.setattr(authz.CachedGate, "admits", admits)
    repo["rows"]["p1"] = repo["rows"]["p1"].model_copy(update={"actor": "human:t"})
    ch = _CH()
    out = asyncio.run(
        decide_as_caller(
            "o",
            "n",
            ["p1"],
            "accept",
            actor="human:t",
            approved_sha256={"p1": _HASH, "p2": _HASH},
            ch=ch,
        )
    )
    assert out[0].decided is False and out[0].code == "not_independent"
    assert ch.inserts == []


def test_proposal_decisions_need_a_writer_and_the_handler_decides_the_rest() -> None:
    """A writer reaches the op: in a namespace that is its own it decides the session
    memories it wrote; everything else stays an administrator's (`proposals.Decider`)."""
    from server.memory.api.ops_proposals import memory_proposal_decide
    from server.operations.base import Role

    assert memory_proposal_decide.required_role is Role.WRITER


def test_graded_runs_cannot_automatically_accept_a_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def policy(*args: Any, **kwargs: Any) -> pp.ProposalPolicy:
        return pp.ProposalPolicy(mode="auto", min_passes=2)

    from server.memory import store as memory_repo

    async def heads(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        # The pending row of `p1` is read, so the policy judges the key.
        return [{"memory_key": "p1"}]

    async def counts(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"p1": p.GradedCounts(passes=20, fails=0)}

    async def decide(*args: Any, **kwargs: Any) -> list[Any]:
        return [p.DecideResult("p1", True, "active")]

    monkeypatch.setattr(p, "policy_for", policy)
    monkeypatch.setattr(p, "graded_counts", counts)
    monkeypatch.setattr(memory_repo, "pending_heads_by_keys", heads)
    no_text_history(monkeypatch)
    monkeypatch.setattr(p, "decide", decide)
    assert asyncio.run(p.apply_policy("o", "n", ["p1"], ch=object())) == []


def test_decide_changes_only_proposals_and_mirrors_every_decided_row(repo: dict[str, Any]) -> None:
    ch = _CH()
    out = asyncio.run(
        decide_as_caller(
            "o",
            "n",
            ["p1", "fact", "gone"],
            "accept",
            actor="human:t",
            approved_sha256={"p1": _HASH, "p2": _HASH},
            ch=ch,
        )
    )
    assert [(r.memory_key, r.decided, r.status, r.code) for r in out] == [
        ("p1", True, "active", ""),
        ("fact", False, "active", "not_proposed"),
        ("gone", False, "", "not_found"),
    ]
    assert [r["status"] for r in ch.inserts[0]] == ["active"]
    assert ch.inserts[0][0]["requires_review"] == 0
    assert ch.inserts[0][0]["verified_by"] == "human:t"
    assert ch.inserts[0][0]["verified_sha256"] == _HASH
    # an `active` flip is mirrored too (write_versions_by_ids would skip it)
    assert [r["memory_key"] for r in repo["mirror"]] == ["p1"]
    assert repo["audit"] == [("memory.proposal_accept", "human:t", "p1")]


def _vector_rows(monkeypatch: pytest.MonkeyPatch, **verified: int) -> Any:
    """The status mirror as the store runs it, over one vector row per proposal key
    (`verified`: the flag it holds) in a store that reads as FINAL does."""
    from server.memory import store as memory_repo
    from server.memory.store.embeddings import mirror_status_to_embeddings
    from tests.unit.test_embedding_reemit import _LIVE, _RMTCH

    vectors = _RMTCH()
    vectors.emb.extend(
        _LIVE
        | {
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "content_excerpt": "candidate fact",
            "content_sha256": _HASH,
            "status": "proposed",
            "verified": flag,
            "version": 1,
        }
        for key, flag in verified.items()
    )

    async def mirror(batch: list[dict[str, Any]], *, ch: Any = None, **how: Any) -> int:
        vectors.remember(batch)  # the versions the decision wrote are the keys' heads
        return await mirror_status_to_embeddings(batch, ch=vectors, **how)

    async def none_above(*_a: Any, **_k: Any) -> dict[Any, int]:
        return {}

    monkeypatch.setattr(memory_repo, "mirror_status_to_embeddings", mirror)
    monkeypatch.setattr("server.memory.store.versions_above", none_above)
    return vectors


def test_an_accept_returns_with_the_vector_row_saying_what_it_attests(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search hit's `verified` and the `reviewed_only` scan read the vector row, never
    the memory row. Fails when a reviewer's accept returns with the vector row of the
    proposal it attested at `verified` 0, or when the proposer's own accept, which
    removes the attestation the proposal held, returns with one at 1."""
    from server.memory.app import review_routes
    from tests.unit.principals import over_http

    async def rule_off(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(review_routes, "rule_on", rule_off)
    # `mine`: the reviewer's own proposal, of a text a pipeline attested before.
    repo["rows"]["mine"] = _proposal_row("mine", "proposed").model_copy(
        update={"actor": "human:t", "verified_by": "process:ci", "verified_sha256": _HASH}
    )
    vectors = _vector_rows(monkeypatch, p1=0, mine=1)
    ch = _CH()
    with over_http():
        out = asyncio.run(
            decide_as_caller(
                "o",
                "n",
                ["p1", "mine"],
                "accept",
                actor="human:t",
                approved_sha256={"p1": _HASH, "mine": _HASH},
                ch=ch,
            )
        )
    assert [(r.memory_key, r.decided, r.self_accepted) for r in out] == [
        ("p1", True, False),
        ("mine", True, True),
    ]
    assert [(r["memory_key"], r["verified_by"]) for r in ch.inserts[0]] == [
        ("p1", "human:t"),
        ("mine", ""),
    ]
    # Each vector row at the version of the memory row the accept wrote.
    written = {r["memory_key"]: r["version"] for r in ch.inserts[0]}
    copies = {
        r["memory_key"]: (r["status"], r["verified"], r["version"]) for r in vectors.live_emb()
    }
    assert copies == {
        "p1": ("active", 1, written["p1"]),
        "mine": ("active", 0, written["mine"]),
    }


def test_an_accepted_proposal_that_met_a_contradiction_lands_conflicted(
    repo: dict[str, Any],
) -> None:
    ch = _CH()
    asyncio.run(
        decide_as_caller(
            "o",
            "n",
            ["p2"],
            "accept",
            actor="human:t",
            approved_sha256={"p1": _HASH, "p2": _HASH},
            ch=ch,
        )
    )
    assert ch.inserts[0][0]["status"] == "conflicted"
    ids, update = repo["flagged"][0]
    assert (
        ids == ["id-fact"]
        and update["status"] == "conflicted"
        and "id-p2" in update["conflict_with"]
    )


def test_a_peer_the_reviewer_cannot_read_keeps_the_accepted_row_conflicted(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an accept reads its peers under the reviewer's label scope: the live
    peer would read as retired, and the row would land `active` beside it."""
    entry = "finance#0:default_label"
    fact = repo["rows"]["fact"]
    repo["rows"]["fact"] = fact.model_copy(update={"reach_removed": [entry]})

    async def hiding(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={t: (entry,) for t in targets or ()})

    monkeypatch.setattr(label_scope, "_loader", hiding)
    ch = _CH()
    asyncio.run(
        decide_as_caller(
            "o", "n", ["p2"], "accept", actor="human:t", approved_sha256={"p2": _HASH}, ch=ch
        )
    )
    assert ch.inserts[0][0]["status"] == "conflicted"
    assert ch.inserts[0][0]["conflict_with"] == ["id-fact"]
    ((ids, update),) = repo["flagged"]
    assert ids == ["id-fact"] and update["status"] == "conflicted"


def test_reject_records_the_reason(repo: dict[str, Any]) -> None:
    ch = _CH()
    asyncio.run(
        decide_as_caller(
            "o",
            "n",
            ["p1"],
            "reject",
            actor="human:t",
            reason="3 fails",
            approved_sha256={"p1": _HASH},
            ch=ch,
        )
    )
    row = ch.inserts[0][0]
    assert (row["status"], row["rejection_reason"]) == ("rejected", "3 fails")


def test_the_reject_audit_row_holds_the_reasons_length_alone(repo: dict[str, Any]) -> None:
    """The reason is kept on the rejected row, which erasure reaches; the audit row,
    which it does not and any viewer reads, keeps its length and no hash of it."""
    reason = "Dana Reyes says the vault code 4417 is wrong"
    asyncio.run(
        decide_as_caller(
            "o",
            "n",
            ["p1"],
            "reject",
            actor="human:t",
            approved_sha256={"p1": _HASH, "p2": _HASH},
            reason=reason,
            ch=_CH(),
        )
    )
    (subject,) = repo["subjects"]
    assert "4417" not in str(subject)
    assert subject["reason"] == {"chars": len(reason)}


def test_a_policy_decision_audit_row_records_the_policy(
    repo: dict[str, Any],
) -> None:
    """Loom's own reason is the owner's policy: configuration, kept readable."""
    policy = pp.ProposalPolicy(mode="auto", reject_after_fails=3)
    asyncio.run(
        p.decide(
            "o",
            "n",
            ["p1"],
            "reject",
            actor="process:proposal_policy",
            decider=p.INTERNAL,
            reason=f"owner policy: {policy.model_dump_json()}",
            policy=policy,
            ch=_CH(),
        )
    )
    (subject,) = repo["subjects"]
    assert subject["policy"] == {
        "mode": "auto",
        "min_passes": 2,
        "max_fails": 0,
        "reject_after_fails": 3,
    }
    assert "reason" not in subject


def test_an_accepted_proposal_is_announced_as_written(repo: dict[str, Any]) -> None:
    """The proposal was never served: accepting it is the key's first served write."""
    asyncio.run(
        decide_as_caller(
            "o",
            "n",
            ["p1", "fact"],
            "accept",
            actor="human:t",
            approved_sha256={"p1": _HASH, "p2": _HASH},
            ch=_CH(),
        )
    )
    assert repo["announced"] == [("memory.written", "p1")]


def test_a_rejected_proposal_is_not_announced(repo: dict[str, Any]) -> None:
    """A rejected proposal was never served or announced: nothing changed for a reader."""
    asyncio.run(
        decide_as_caller(
            "o",
            "n",
            ["p1"],
            "reject",
            actor="human:t",
            approved_sha256={"p1": _HASH, "p2": _HASH},
            ch=_CH(),
        )
    )
    assert repo["announced"] == []


def test_apply_policy_does_nothing_under_manual(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _policy(*a: Any, **k: Any) -> pp.ProposalPolicy:
        return pp.ProposalPolicy()

    async def _boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("manual mode must not read or decide")

    from server.memory import store as memory_repo

    monkeypatch.setattr(p, "policy_for", _policy)
    monkeypatch.setattr(memory_repo, "pending_heads_by_keys", _boom)
    assert asyncio.run(p.apply_policy("o", "n", ["p1"], ch=object())) == []


def test_set_input_takes_proposed_and_the_output_names_the_status() -> None:
    from server.memory.api.models_crud import MemorySetInput, MemorySetOutput

    inp = MemorySetInput(
        org="o", namespace="n", agent="a", memory_key="k", value="v", proposed=True
    )
    assert inp.proposed is True
    assert "status" in MemorySetOutput.model_fields


def test_mark_peers_keeps_a_proposal_on_trial(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory import store as memory_repo
    from server.memory.app import conflicts

    writes: list[tuple[list[str], dict[str, Any]]] = []

    async def _write(org: str, ids: list[str], update: Any, *, ch: Any = None, **_: Any) -> int:
        row = (
            _proposal_row("new", "proposed") if ids == ["new"] else _proposal_row("peer", "active")
        )
        writes.append((ids, update(row)))
        return 1

    async def _get(mid: str, **kw: Any) -> Any:
        return _proposal_row(mid, "active")

    monkeypatch.setattr(memory_repo, "write_versions_by_ids", _write)
    monkeypatch.setattr(memory_repo, "own_heads_by_ids", heads_from(_get))
    asyncio.run(
        conflicts.mark_peers_conflicted(
            org="o", namespace="ns", new_memory_id="new", peer_ids=["peer"]
        )
    )
    assert writes == [
        (["new"], {"status": "proposed", "conflict_with": ["peer"]})
    ]  # peers untouched


def test_decide_input_bounds() -> None:
    from server.memory.api.models_proposals import MemoryProposalDecideInput

    with pytest.raises(ValidationError):
        MemoryProposalDecideInput(org="o", namespace="n", memory_keys=[], decision="accept")
    with pytest.raises(ValidationError):
        MemoryProposalDecideInput(org="o", namespace="n", memory_keys=["k"], decision="maybe")  # type: ignore[arg-type]


def test_a_proposal_supersedes_nothing_on_any_refines_path(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory import store as memory_repo
    from server.memory.app import conflicts
    from server.memory.domain import conflicts as conflict_rules

    async def _get(mid: str, **kw: Any) -> Any:
        return _proposal_row("new", "proposed")

    async def _never(*a: Any, **k: Any) -> Any:
        raise AssertionError("a proposal must not supersede its peers")

    monkeypatch.setattr(memory_repo, "get_by_id", _get)
    monkeypatch.setattr(memory_repo, "supersede_duplicates", _never)
    peer = conflict_rules.ConflictPeer(
        memory_id="p",
        memory_key="old",
        agent="a",
        user_id="-",
        session_id="-",
        similarity=0.9,
        pinned=False,
        canonical="old",
    )
    n = asyncio.run(
        conflicts.apply_refines(
            org="o",
            namespace="n",
            new_memory_id="new",
            new_memory_key="k",
            refined_peers=[peer],
            ch=object(),
        )
    )
    assert n == 0


def test_acceptance_requires_the_reviewed_content_hash(repo):
    ch = _CH()
    out = asyncio.run(decide_as_caller("o", "n", ["p1"], "accept", actor="human:t", ch=ch))
    assert not out[0].decided and out[0].code == "hash_required"
    assert ch.inserts == []


def test_an_agent_cannot_replace_the_content_after_it_was_reviewed(repo):
    repo["rows"]["p1"] = repo["rows"]["p1"].model_copy(update={"value": "replacement fact"})
    ch = _CH()
    out = asyncio.run(
        decide_as_caller(
            "o", "n", ["p1"], "accept", actor="human:t", approved_sha256={"p1": _HASH}, ch=ch
        )
    )
    assert not out[0].decided and out[0].code == "changed" and ch.inserts == []


def test_an_unreadable_alias_directory_cannot_establish_an_independent_reviewer(repo, monkeypatch):
    async def unavailable(*args, **kwargs):
        raise TimeoutError("directory unavailable")

    monkeypatch.setattr("server.auth.aliases.read_aliases", unavailable)
    ch = _CH()
    with pytest.raises(TimeoutError):
        asyncio.run(
            decide_as_caller(
                "o", "n", ["p1"], "accept", actor="human:t", approved_sha256={"p1": _HASH}, ch=ch
            )
        )
    assert ch.inserts == []


def test_a_linked_alias_cannot_approve_its_own_proposal(repo, monkeypatch):
    async def linked(*args, **kwargs):
        return ["t", "contact"]

    monkeypatch.setattr("server.auth.aliases.read_aliases", linked)
    repo["rows"]["p1"] = repo["rows"]["p1"].model_copy(update={"actor": "human:CONTACT"})
    ch = _CH()
    out = asyncio.run(
        decide_as_caller(
            "o", "n", ["p1"], "accept", actor="human:t", approved_sha256={"p1": _HASH}, ch=ch
        )
    )
    assert not out[0].decided and out[0].code == "not_independent" and ch.inserts == []


def test_a_human_administrator_can_accept_what_a_pipeline_proposed(repo):
    """A pipeline's actor names no principal, so every reviewer is independent of it."""
    repo["rows"]["p1"] = repo["rows"]["p1"].model_copy(update={"actor": "process:consolidation"})
    ch = _CH()
    out = asyncio.run(
        decide_as_caller(
            "o", "n", ["p1"], "accept", actor="human:t", approved_sha256={"p1": _HASH}, ch=ch
        )
    )
    assert out[0].decided and len(ch.inserts) == 1


async def test_listing_decodes_the_native_fixed_string_hash(monkeypatch):
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals_ops

    class CH:
        async def query_all(self, sql, params=None, **kwargs):
            # The locate answers the stored hash; the reads beside it answer nothing.
            if "content_sha256" in sql and "loom.memory_versions" not in sql:
                return [
                    {
                        "agent": "a",
                        "user_id": "-",
                        "session_id": "-",
                        "memory_key": "p",
                        "mid": "m",
                        "namespace": "n",
                        "version": 1,
                        "content_sha256": _HASH.encode(),
                    }
                ]
            return []

    async def policy(*args, **kwargs):
        return pp.ProposalPolicy()

    monkeypatch.setattr(proposals_ops, "get_client", CH)
    monkeypatch.setattr(p, "policy_for", policy)
    out = await proposals_ops.handle_memory_proposals(MemoryProposalsInput(org="o", namespace="n"))
    assert out.proposals[0].content_sha256 == _HASH


class _CountingCH:
    def __init__(self, n: int = 0) -> None:
        self.n = n
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any):
        self.calls.append((sql, dict(params or {})))
        return [{"n": self.n}] if "count()" in sql else []


@pytest.mark.parametrize("count_only", [True, False])
@pytest.mark.parametrize("sequential", [True, False])
async def test_a_proposal_read_waits_for_committed_rows(monkeypatch, count_only, sequential):
    from server.core.ch import sequential_reads_active
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals_ops

    calls = []

    async def admit(org, namespace):
        calls.append((org, namespace))
        return sequential

    class CheckingCH(_CountingCH):
        async def query_all(self, *args, **kwargs):
            assert calls == [("o", "n")]
            assert sequential_reads_active() == sequential
            return await super().query_all(*args, **kwargs)

    async def policy(*args, **kwargs):
        return pp.ProposalPolicy()

    ch = CheckingCH()
    monkeypatch.setattr(proposals_ops, "_admit_proposals", admit)
    monkeypatch.setattr(proposals_ops, "get_client", lambda: ch)
    monkeypatch.setattr(p, "policy_for", policy)
    await proposals_ops.handle_memory_proposals(
        MemoryProposalsInput(org="o", namespace="n", count_only=count_only)
    )
    assert ch.calls and not sequential_reads_active()


@pytest.mark.parametrize("count_only", [True, False])
async def test_parked_memory_rows_prevent_a_stale_queue(monkeypatch, count_only):
    from server.core import pg, unconfirmed
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals_ops
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.store import pg_memory

    ch = _CountingCH()

    async def listing():
        return None

    async def barrier(org, namespaces, owed, *, parked, marked):
        assert (org, namespaces, owed, parked) == ("o", ["n"], pg_memory.MEMORY_ROW, "history")
        assert not marked
        return pg_memory.Barrier({}, parked=True)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(unconfirmed, "listing", listing)
    monkeypatch.setattr(pg_memory, "barrier", barrier)
    monkeypatch.setattr(proposals_ops, "get_client", lambda: ch)
    with pytest.raises(ProjectionBehindError, match="parked"):
        await proposals_ops.handle_memory_proposals(
            MemoryProposalsInput(org="o", namespace="n", count_only=count_only)
        )
    assert not ch.calls


async def test_postgres_publication_skips_ambiguous_keys_before_the_cap(monkeypatch):
    from unittest.mock import AsyncMock

    from server.core import pg
    from server.memory.store import pending_heads_by_keys, pg_memory

    rows = [
        {"namespace": "n", "memory_key": key, "agent": agent, "content_sha256": _HASH}
        for key, agent in [("tips/a", "-"), ("tips/a", "other"), ("tips/b", "-")]
    ]
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "live_key_heads", AsyncMock(return_value=rows))
    keys = ["tips/a", "tips/b"]
    unique = await pending_heads_by_keys(
        "o", "n", keys, cap=2, unambiguous_only=True, every_row=True
    )
    assert unique == [rows[2]]
    assert await pending_heads_by_keys("o", "n", keys, cap=2) == rows


async def test_parked_memory_rows_hold_automatic_publication(monkeypatch):
    """A parked active or rejected copy can be absent from the group in ClickHouse."""
    from unittest.mock import AsyncMock

    from server.core import pg, unconfirmed
    from server.memory.app import team_promotion
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.store import pg_memory
    from tests.unit.ch_fake import RecordingCH

    ch = RecordingCH()
    barrier = AsyncMock(return_value=pg_memory.Barrier({}, parked=True))
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(unconfirmed, "listing", AsyncMock(return_value=None))
    monkeypatch.setattr(pg_memory, "barrier", barrier)
    monkeypatch.setattr(team_promotion, "permitted", AsyncMock(return_value=True))
    rule = pp.TeamPromotion(key_prefix="tips/", topic="lesson")
    heads = [{"memory_key": "tips/a", "content_sha256": _HASH}]
    with pytest.raises(ProjectionBehindError, match="parked"):
        await team_promotion.candidates("o", "n", rule, heads, {"tips/a"}, ch)
    barrier.assert_awaited_once_with(
        "o", ["n"], pg_memory.MEMORY_ROW, parked="history", marked=False
    )
    assert not ch.calls


async def test_count_only_answers_every_pending_proposal_past_the_scan_cap(monkeypatch):
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals_ops
    from server.settings import settings

    ch = _CountingCH(n=settings.memory_proposals_scan_cap + 500)

    async def policy(*args, **kwargs):
        return pp.ProposalPolicy()

    monkeypatch.setattr(proposals_ops, "get_client", lambda: ch)
    monkeypatch.setattr(p, "policy_for", policy)
    out = await proposals_ops.handle_memory_proposals(
        MemoryProposalsInput(org="o", namespace="n", count_only=True)
    )
    assert out.total == settings.memory_proposals_scan_cap + 500 and out.proposals == []
    [(sql, _)] = ch.calls
    assert "count()" in sql and "value" not in sql and "LIMIT" not in sql


async def test_count_only_counts_what_the_listing_would_list(monkeypatch):
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals_ops

    ch = _CountingCH()

    async def policy(*args, **kwargs):
        return pp.ProposalPolicy()

    monkeypatch.setattr(proposals_ops, "get_client", lambda: ch)
    monkeypatch.setattr(p, "policy_for", policy)
    narrow = {"org": "o", "namespace": "n", "prefix": "lesson_", "tags": ["deploy"]}
    await proposals_ops.handle_memory_proposals(MemoryProposalsInput(**narrow, count_only=True))
    await proposals_ops.handle_memory_proposals(MemoryProposalsInput(**narrow))
    (count_sql, count_params), (list_sql, list_params) = ch.calls[0], ch.calls[1]

    def where(sql: str) -> str:
        return sql.split("WHERE", 1)[1].split("ORDER BY")[0].strip()

    list_params.pop("cap")
    assert where(count_sql) == where(list_sql) and count_params == list_params
    assert count_params["p"] == "lesson_" and count_params["tags"] == ["deploy"]


# The response model's default policy is manual: a count answers the namespace's own.
async def test_count_only_answers_the_namespace_policy(monkeypatch):
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals_ops

    auto = pp.ProposalPolicy(mode="auto", min_passes=3, reject_after_fails=2)

    async def policy(org, namespace, **kwargs):
        assert (org, namespace) == ("o", "n")
        return auto

    monkeypatch.setattr(proposals_ops, "get_client", lambda: _CountingCH(n=4))
    monkeypatch.setattr(p, "policy_for", policy)
    out = await proposals_ops.handle_memory_proposals(
        MemoryProposalsInput(org="o", namespace="n", count_only=True)
    )
    assert out.model_dump(mode="json") == {
        "proposals": [],
        "total": 4,
        "policy": {
            "mode": "auto",
            "min_passes": 3,
            "max_fails": 0,
            "reject_after_fails": 2,
            "promotion": None,
        },
        # A count is not a page: it carries no cursor.
        "next_cursor": "",
        # Only a count of `mine` answers the capture review counts.
        "expiring_3d": 0,
        "corrected_7d": 0,
        "capture_ttl_days": 0,
        # No proposal on a count, so no label to explain.
        "legend": "",
    }


async def test_count_only_refuses_a_ready_filter_in_the_handler(monkeypatch):
    from server.core import errors
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals_ops

    def no_client():
        raise AssertionError("the refusal reads nothing")

    monkeypatch.setattr(proposals_ops, "get_client", no_client)
    # The model takes the pair, so the transports run the grant check before this refusal.
    inp = MemoryProposalsInput(org="o", namespace="n", count_only=True, only="ready")
    with pytest.raises(errors.ValidationError, match="count_only"):
        await proposals_ops.handle_memory_proposals(inp)


def test_count_only_with_ready_is_refused_after_the_grant_check_on_both_transports(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import server.transport.mcp_call as mcp_call
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates
    from server.transport import http as http_mod
    from tests.unit.mcp_probe import serve_probe

    tokens = serve_probe(monkeypatch)["tokens"]
    op = OPERATIONS_BY_NAME["memory.proposals"]
    monkeypatch.setattr(http_mod, "ALL_OPERATIONS", [op])
    app = FastAPI()
    app.include_router(http_mod.build_router())
    http = TestClient(app)

    async def authorize(_op: Any, auth: Any, *_a: Any, **_k: Any) -> None:
        if auth.subject == "intruder":
            raise PermissionError("not a member")

    monkeypatch.setattr(gates, "authorize", authorize)
    body = {"org": "acme", "namespace": "team", "count_only": True, "only": "ready"}
    for who, code in (("intruder", "AUTH_INSUFFICIENT"), ("alice", "VALIDATION_FAILED")):
        r = http.post("/v1/memory.proposals", json=body, headers={"Authorization": f"Bearer {who}"})
        assert r.json()["detail"]["code"] == code, r.text
        params = {"name": op.mcp_tool_name, "arguments": dict(body)}
        out = asyncio.run(mcp_call._call_tool(1, params, auth=tokens[who]))
        assert out["result"]["structuredContent"]["code"] == code, out


async def test_usage_counts_fall_back_when_the_totals_read_fails(monkeypatch):
    """The totals statement raises to its caller; the proposals listing is the caller
    that answers without the counts and says so."""
    from server.memory.app import proposals_ops
    from server.memory.store import usage

    class Down:
        async def query_all(self, sql, params=None, **_):
            raise RuntimeError("usage totals unreadable")

    class Up:
        async def query_all(self, sql, params=None, **_):
            assert "FROM loom.memory_usage_totals" in sql
            assert (params["org"], params["nss"], params["ids"]) == ("o", ["n"], ["m1"])
            return [{"namespace": "n", "mid": "m1", "used": 3, "harm": 1, "evidence": 2}]

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        proposals_ops.degradations, "partial", lambda op, effect, e: noted.append((op, effect))
    )
    with pytest.raises(RuntimeError, match="unreadable"):
        await usage.usage_totals_of("o", [("n", "m1")], ch=Down())
    # Unread, which is not the same answer as no counter.
    page = [{"mid": "m1", "namespace": "n"}]
    assert await proposals_ops._usage_counts(Down(), "o", "n", page) is None
    assert noted == [("memory.proposals", "usage_unread")]
    assert await proposals_ops._usage_counts(Up(), "o", "n", page) == {("n", "m1"): (3, 1, 2)}
    # No id, no statement: a client that fails every read is never asked.
    assert await usage.usage_totals_of("o", [], ch=Down()) == {}


@pytest.mark.parametrize(
    "case",
    [
        "publish",
        "manual",
        "failed",
        "too few",
        "same author",
        "same source",
        "revoked",
        "conflict",
        "sensitive",
        "telemetry",
        "contact",
        "no consent",
        "stale",
        "harm",
        "policy changed",
        "review enabled",
        "missing source",
        "unrelated topic",
        "old rule",
        "support rejected",
        "support paused",
        "busy",
        "flush failed",
    ],
)
async def test_publish_identical_contributions_only_under_both_rules(
    case: str, repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext
    from unittest.mock import AsyncMock

    from server.memory.app import run_feedback
    from server.memory.app import team_promotion as team
    from server.memory.domain.delete_marks import copy_rule_trace
    from server.memory.store.pg_memory import AdmissionContendedError

    monkeypatch.setattr(team.leases, "holding", lambda *a, **kw: nullcontext(case != "busy"))
    monkeypatch.setattr(
        run_feedback, "labels_landed", AsyncMock(return_value=case != "flush failed")
    )
    keys = ["tips/a", "tips/b"]
    rule = pp.TeamPromotion(topic="lesson", key_prefix="tips/", min_contributors=2)
    policy = pp.ProposalPolicy(promotion=rule)
    policies = [policy, pp.ProposalPolicy() if case == "policy changed" else policy]
    monkeypatch.setattr(p, "policy_for", AsyncMock(side_effect=policies))
    monkeypatch.setattr(team, "permitted", AsyncMock(side_effect=[True, case != "review enabled"]))
    rules = []
    tags = ["share-with-team", "lesson", "auto-publish"]
    for index, key in enumerate(keys):
        owner = "one" if not index or case == "same author" else "two"
        source = "first" if not index or case == "same source" else "second"
        rid = "rule" + str(index)
        rules.append(
            dict(
                enabled=case != "revoked",
                rule_id=rid,
                owner=owner,
                from_namespace=source,
                revision=2 if case == "old rule" else 1,
                conditions='{"tags_all":["share-with-team"]}'
                if case == "manual"
                else '{"tags_all":["share-with-team","auto-publish"]}',
            )
        )
        row = _proposal_row(key, "proposed").model_copy(
            update=dict(
                memory_type="semantic",
                version=1_800_000_000_000_000_000,
                actor="human:" + owner,
                agent="-",
                user_id="-",
                session_id="-",
                source_trace=copy_rule_trace(rid, 1),
                cross_promoted_from_namespace=source,
                cross_promoted_from_memory_id="d64c94c7-a7c3-4e36-8ddf-f8713990ad70",
                tags=tags,
                pinned=False,
                requires_review=True,
                expires_at=None,
            )
        )
        repo["rows"][key] = row
    changes = {
        "conflict": {"conflict_with": ["id-fact"]},
        "sensitive": {"sensitivity": "high"},
        "telemetry": {"tags": [*tags, "telemetry:session"]},
        "contact": {"entities": ["person@example.com"]},
        "no consent": {"tags": tags[:2]},
        "missing source": {"cross_promoted_from_namespace": ""},
        "unrelated topic": {"tags": tags[::2]},
    }
    first = repo["rows"][keys[0]]
    repo["rows"][keys[0]] = first.model_copy(update=changes.get(case, {}))
    reads = 0

    async def heads(org: str, namespace: str, names: list[str], **kw: Any) -> list[Any]:
        nonlocal reads
        reads += 1
        if reads == 3 and case == "support rejected":
            repo["rows"][keys[1]] = repo["rows"][keys[1]].model_copy(
                update={"version": 2, "status": "rejected"}
            )
        if reads == 3 and case == "support paused":
            rules[1]["enabled"] = False
        if reads == 3 and case == "stale":
            repo["rows"][keys[0]] = first.model_copy(update={"version": 2})
        return [
            dict(
                memory_key=k,
                memory_id=repo["rows"][k].memory_id,
                version=repo["rows"][k].version,
                content_sha256=_HASH,
            )
            for k in names
        ]

    no_text_history(monkeypatch)
    grades = p.GradedCounts(passes=1 if case == "too few" else 2, fails=int(case == "failed"))
    counted = AsyncMock(return_value={keys[0]: grades})
    monkeypatch.setattr(p, "graded_counts", counted)
    monkeypatch.setattr(team.memory, "pending_heads_by_keys", heads)
    monkeypatch.setattr(team.proposals, "promotion_groups", AsyncMock(return_value={_HASH: keys}))
    monkeypatch.setattr(team.stored_rules, "list_live", AsyncMock(return_value=rules))
    monkeypatch.setattr(
        team.usage,
        "usage_totals_of",
        AsyncMock(return_value={(first.namespace, first.memory_id): (0, int(case == "harm"), 0)}),
    )
    ch = _CH()
    if case == "support rejected":
        with pytest.raises(AdmissionContendedError):
            await p.apply_policy("o", "n", keys[:1], ch=ch)
        assert not ch.inserts and not repo["audit"]
        return
    result = await p.apply_policy("o", "n", keys[:1], ch=ch)
    assert counted.call_args.kwargs["floors"] == {keys[0]: 1_800_000_000}
    if case != "publish":
        assert result == [] and ch.inserts == [] and not repo["audit"]
        return
    assert [(d.memory_key, d.decision, d.counts, d.row.memory_id) for d in result] == [
        (keys[0], "accept", grades, first.memory_id)
    ]
    ((saved,),) = ch.inserts
    assert saved["status"] == "active" and not saved["requires_review"]
    assert saved["actor"] == "human:one" and saved["source_trace"] == first.source_trace
    assert not saved["verified_by"] and not saved["verified_sha256"] and not saved["verified_at"]
    assert repo["audit"] == [("memory.proposal_accept", "process:curator", keys[0])]
    assert repo["subjects"][0]["policy_accepted"]
    assert repo["announced"] == [("memory.written", keys[0])]
    assert repo["mirror"] == [saved]


def test_publication_needs_an_explicit_complete_rule() -> None:
    for bad in (
        {"key_prefix": "*", "topic": "lesson"},
        {"key_prefix": "tips/", "topic": "auto-publish"},
        {"key_prefix": "tips/", "topic": "lesson", "min_passes": True},
        {"key_prefix": "tips/", "topic": "lesson", "min_passes": 1},
        {"key_prefix": "tips/", "topic": "lesson", "min_members": 2},
    ):
        assert pp.parse_policy({"promotion": bad}) == pp.ProposalPolicy()
        stored = {"mode": "auto", "reject_after_fails": 2, "promotion": bad}
        assert pp.parse_policy(stored) == pp.ProposalPolicy(mode="auto", reject_after_fails=2)
        with pytest.raises(ValidationError):
            pp.ProposalPolicy.model_validate(stored)


@pytest.mark.parametrize("guard", ["review", "writer_proposals", "protection", "open"])
async def test_team_promotion_respects_registry_guards(
    monkeypatch: pytest.MonkeyPatch, guard: str
) -> None:
    from unittest.mock import AsyncMock

    from server.memory.app import team_promotion as team
    from server.memory.domain.review_policy import NamespaceRules

    monkeypatch.setattr(type(team.settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(team.curator_gates, "mode_on", AsyncMock(return_value=True))
    monkeypatch.setattr(team.curator_gates, "served", AsyncMock(return_value="open"))
    rules = NamespaceRules(**({guard: "on"} if guard != "open" else {}))
    monkeypatch.setattr(team.review_gate, "read", AsyncMock(return_value={"n": rules}))
    assert await team.permitted("o", "n", object()) == (guard == "open")


def test_contributors_need_a_distinct_source_each() -> None:
    from server.memory.domain.team_contribution import enough_contributors

    pairs = [("a", "one"), ("a", "two"), ("b", "three"), ("c", "three")]
    assert enough_contributors(pairs, 2)
    assert not enough_contributors(pairs, 3)
    assert enough_contributors([*pairs, ("b", "one")], 3)
