"""User corrections in a session capture (docs/features/memory/user-corrections.md): the
served memories the extractor is shown beside its nearest rows (`served_context`), the
forget guard those rows need (`without_head_links`), and the recorder that writes the
user turns a capture examined and the corrections found in them (`record`)."""

from __future__ import annotations

import logging
from typing import Any

import server.memory.store as memory_repo
from server.core.ch import get_client, set_query_tag
from server.core.datetimes import naive_utc_now
from server.core.instances import every_live_replica_at
from server.core.naming import named
from server.identity.app.request_scope import request_scope
from server.identity.app.user_corrections_switch import counting
from server.memory.app.blacklist_guard import find_match
from server.memory.app.chunk_projection import message_index_to_evidence_id
from server.memory.app.extract.keys import _sanitize_key
from server.memory.app.extract.line_isolation import capture_line, in_line_rows
from server.memory.app.pipeline_state import WorkflowState
from server.memory.app.provenance import session_owner, writer_actor
from server.memory.domain import fact_scope, memory_stage
from server.memory.domain import user_corrections as uc
from server.memory.domain.forget_requests import is_forget_request
from server.memory.domain.sensitivity import value_reads_high
from server.memory.domain.trust import row_content_sha256
from server.memory.store import read_receipts as read_receipts_store
from server.memory.store import refusals
from server.memory.store import user_corrections as store
from server.observability import degradations
from server.observability.metrics import record_memory_drop
from server.settings import settings

log = logging.getLogger(__name__)

_OP = "memory.set_from_messages"
_TEXT = ("claim", "instruction", "excerpt")


async def asked(state: WorkflowState) -> bool:
    """Whether the capture's extractor is asked for user corrections: the capture declared
    that it counts them, it is a coding plugin's session capture whose turns a model reads,
    the namespace counts them (`counting`, which reads the setting), and every live replica
    runs the migration, so each one's erasure knows the table."""
    if not (
        state.count_user_corrections
        and settings.memory_extract_session_captures
        and memory_stage.is_coding_capture(state.extra_tags)
        and await counting(state.org, state.namespace)
    ):
        return False
    if not every_live_replica_at(uc.MIGRATION):
        degradations.partial(_OP, "user_corrections_unrecorded", "a live replica is older")
        return False
    return True


async def served_context(state: WorkflowState) -> tuple[list[str], list[dict[str, str]]]:
    """For a capture asked for user corrections, the keys the session was served (the
    stash, then the run's receipt keys) and the heads of at most `SERVED_HEADS` of them the
    window's user turns share a word with, as `_fetch_relevant_existing_memories` dicts:
    what a correction can name as contradicted or stated, whatever the window's length.
    Fail-open: (stash, [])."""
    stash = list(state.served_keys)
    if not state.ask_user_corrections:
        return stash, []
    try:
        receipts = (
            await read_receipts_store.keys_served_to_run(
                state.org,
                state.namespace,
                state.run_id,
                uc.served_since(state.messages, state.observation_date),
                uc.SERVED_READ,
            )
            if named(state.run_id) and settings.read_receipts_enabled
            else []
        )
        served = uc.served_order(stash, receipts)
        known = {str(m.get("memory_key") or "") for m in state.existing_memories}
        wanted = [k for k in served if k not in known]
        if not wanted:
            return served, []
        # The agent axis is open: a search serves every agent's rows. A 'high' row, or one
        # whose value reads high, never goes into a prompt; nor does a row of another line.
        everyone = memory_repo.Identity(
            org=state.org,
            namespace=state.namespace,
            agent="*",
            user_id=state.user_id,
            session_id="*",
        )
        rows = await memory_repo.get_many_by_keys(
            everyone, wanted, scope=request_scope(), exclude_high_sensitivity=True
        )
        kept = in_line_rows([r for r in rows if not value_reads_high(r.value)], capture_line(state))
        by_key = {r.memory_key: r for r in kept}
        said = " ".join(
            str(m.get("content") or "") for m in state.messages if m.get("role") == "user"
        )
        picked = uc.pick_served([(k, str(r.value)[:200]) for k, r in by_key.items()], wanted, said)
    except Exception as e:  # noqa: BLE001 — served heads are extraction context; the capture goes on
        degradations.partial(_OP, "served_heads_unread", e)
        return stash, []
    return served, [_head(by_key[k]) for k in picked]


def _head(row: Any) -> dict[str, str]:
    return {
        "memory_key": row.memory_key,
        "value": str(row.value)[:200],
        # The stored hash: a later revision of the row no longer matches the event.
        "content_sha256": row_content_sha256(row),
        "scope": fact_scope.scope_id(row.tags, row.session_id),
    }


def without_head_links(
    entries: list[dict[str, Any]], heads: list[dict[str, str]], rows: set[str]
) -> list[dict[str, Any]]:
    """`entries` with each forget entry's links to a served head the forget candidates
    (`rows`) lack removed, as copies; `entries` is not changed. Only the links go: an
    entry's own key and bare key still reach `forget_targets`, which retires them as today."""
    gone = {
        k
        for h in heads
        if (raw := str(h.get("memory_key") or ""))
        for k in (raw, _sanitize_key(raw))  # the form `_resolve_index_links` gives a link
    } - rows
    if not gone:
        return entries
    return [
        {**f, "linked_keys": [lk for lk in f["linked_keys"] if str(lk or "").strip() not in gone]}
        if is_forget_request(f) and f.get("linked_keys")
        else f
        for f in entries
    ]


async def record(state: WorkflowState, msgs: list[dict[str, Any]], evidence_ids: list[str]) -> None:
    """Write the user turns of a capture asked for user corrections and the corrections the
    extractor found in them, through the refusal fence. An error is logged and noted, never
    raised: the capture stands."""
    if not state.ask_user_corrections:
        return
    set_query_tag("memory.user_corrections.record")
    try:
        await _record(state, msgs, evidence_ids)
    except Exception as e:  # noqa: BLE001 — a user correction event must not fail the capture
        log.warning("user corrections of %s/%s not recorded: %s", state.org, state.namespace, e)
        degradations.partial(_OP, "user_corrections_unrecorded", e)


async def _record(
    state: WorkflowState, msgs: list[dict[str, Any]], evidence_ids: list[str]
) -> None:
    if state.user_corrections is None:
        # The reply carried no list: "no data" for the window, never a false zero.
        record_memory_drop(stage="user_corrections", reason="corrections_key_missing")
        return
    found, drops = uc.validate(
        state.user_corrections, msgs, state.last_messages, state.prompt_memories()
    )
    for reason, n in drops.items():
        record_memory_drop(stage="user_corrections", reason=reason, n=n)
    served = set(state.served_keys)
    if unserved := [c.memory_key for c in found if c.memory_key and c.memory_key not in served]:
        served |= await read_receipts_store.keys_read_in_session(
            state.org,
            state.namespace,
            unserved,
            uc.served_since(msgs, state.observation_date),
            session_id=state.session_id,
            run_id=state.run_id,
        )
    texts = await _texts(state, msgs, found)
    repo = uc.repo_tag(state.extra_tags)
    evidence = message_index_to_evidence_id(msgs, evidence_ids)
    now = naive_utc_now()
    base = {
        "org": state.org,
        "namespace": state.namespace,
        "agent": state.agent,
        "user_id": state.user_id,
        "session_id": state.session_id,
        "run_id": state.run_id,
        "author": session_owner(),
        "actor": writer_actor(),
        "source_class": "derived",
        "repo_tag": repo,
        "version": uc.CAPTURE_VERSION,
    }

    def row(i: int, kind: str, **fields: Any) -> dict[str, Any]:
        m = msgs[i]
        return store.event_row(
            **base,
            kind=kind,
            event_id=uc.event_id(
                state.org, state.namespace, state.session_id, uc.turn_key(m), kind
            ),
            observed_at=uc.observed_at(m, state.observation_date, now),
            msg_id=str(m.get("msg_id") or ""),
            evidence_id=evidence.get(i, ""),
            **fields,
        )

    turns = [
        row(i, "turn")
        for i, m in enumerate(msgs)
        if m.get("role") == "user"
        and str(m.get("content") or "").strip()
        and not uc.is_switch_turn(m.get("content"))
    ]
    corrections = [
        row(
            c.turn,
            "correction",
            group_key=uc.group_key(repo, c.stated_key, c.memory_key, c.subject),
            subject=c.subject,
            memory_key=c.memory_key,
            memory_sha256=c.memory_sha256,
            served=int(bool(c.memory_key) and c.memory_key in served),
            stated_key=c.stated_key,
            **text,
        )
        for c, text in zip(found, texts, strict=True)
    ]
    await _blank_forgotten(corrections)
    await store.insert(turns + corrections)


async def _texts(
    state: WorkflowState, msgs: list[dict[str, Any]], found: list[uc.Correction]
) -> list[dict[str, str]]:
    """Each correction's claim, instruction and excerpt: the excerpt only while the
    namespace records conversations, all three blank where the blacklist matches them."""
    if not found:
        return []
    from server.knowledge.app.conversations import namespace_recording_enabled

    recording = await namespace_recording_enabled(state.org, state.namespace)
    out: list[dict[str, str]] = []
    for c in found:
        excerpt = str(msgs[c.turn].get("content") or "")[: uc.EXCERPT_CHARS] if recording else ""
        text = {"claim": c.claim, "instruction": c.instruction, "excerpt": excerpt}
        said = "\n".join(text.values())
        if await find_match(org=state.org, namespace=state.namespace, value=said) is not None:
            record_memory_drop(stage="user_corrections", reason="blacklist")
            text = dict.fromkeys(_TEXT, "")
        out.append(text)
    return out


async def _blank_forgotten(rows: list[dict[str, Any]]) -> None:
    """Blank the text of each row that holds a value its writer deleted: the event still
    counts, and the fence does not refuse the whole block for one such value."""
    texted = [r for r in rows if any(r[c] for c in _TEXT)]
    if not texted:
        return
    policy = [refusals.content_policy_row(r, [r[c] for c in _TEXT if r[c]]) for r in texted]
    _, gone = await refusals.without_forgotten(get_client(), texted, policy)
    for r in gone:
        r.update(dict.fromkeys(_TEXT, ""))
    if gone:
        record_memory_drop(stage="user_corrections", reason="forgotten", n=len(gone))
