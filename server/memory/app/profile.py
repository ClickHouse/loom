"""profile.* handlers — named, char-limited, agent-editable sections.

set/append/replace are thin shims over memory.set/get that pin
memory_type='profile' + a default char_limit; render fans out across
agents to assemble the prompt fragment; activity aggregates
loom.agent_events.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Container, Hashable, Mapping, Sequence
from dataclasses import replace
from html import escape
from typing import Any, Final

from server.auth.fail_closed import keeping_unverified, note_answered_unverified
from server.core import label_scope, naming, per_item_scope, request_work
from server.core.error_summary import error_summary
from server.core.errors import caller_text
from server.core.label_scope import LabelScope
from server.core.logging_config import log_value
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.knowledge.app import item_check
from server.memory.api.models_common import _Identity
from server.memory.api.models_crud import MemoryGetInput, MemorySetInput
from server.memory.api.models_profile import (
    DEFAULT_CHAR_LIMIT,
    ProfileActivityEntry,
    ProfileActivityInput,
    ProfileActivityOutput,
    ProfileAppendInput,
    ProfileMutationOutput,
    ProfileRenderInput,
    ProfileRenderOutput,
    ProfileReplaceInput,
    ProfileSetInput,
)
from server.memory.app import labels
from server.memory.domain.context_layout import escape_data
from server.observability.store.event_reads import MASKED_EVENTS, served_labels
from server.settings import settings

log = logging.getLogger(__name__)

# The table the render reads, which names each row's writer (`label_scope.OWN_ACTOR_COLUMNS`),
# so a label set read on the reader's own rows alone is read on the caller's.
_MEMORY: Final = "loom.memory"


def _canonical_json_str(s: str) -> str:
    """The canonical-JSON form the server measures `value` against char_limit,
    mirrored here so the handler can return an accurate value_length."""
    return json.dumps(s)


def profile_user_clause(
    scope: str, user_id: str | None, session_id: str | None
) -> tuple[str, dict[str, Any]]:
    """The user/session predicate for a profile render under a read scope. `namespace` adds
    nothing. `own_user` keeps this user's
    sections AND the namespace-level ones (user_id '-': a persona authored for
    the namespace is not another user's memory); `own_session` narrows the
    same way on session_id. Pure, unit-tested."""
    if scope == "namespace" or not user_id:
        return "", {}
    clause = "AND (user_id = {uid:String} OR user_id = '-')"
    params: dict[str, Any] = {"uid": user_id}
    if scope == "own_session" and session_id:
        clause += " AND (session_id = {sid:String} OR session_id = '-')"
        params["sid"] = session_id
    return clause, params


def _to_memory_set_input(
    inp: ProfileSetInput | _Identity,
    *,
    label: str,
    value: str,
    char_limit: int,
    if_match_sha256: str = "",
    source_trace: str = "",
) -> MemorySetInput:
    """Build a MemorySetInput from a profile input. Pins memory_type +
    char_limit; carries the caller's source_trace so provenance can class an
    LLM-folded section `derived`."""
    return MemorySetInput(
        org=inp.org,
        namespace=inp.namespace,
        agent=inp.agent,
        user_id=inp.user_id,
        session_id=inp.session_id,
        run_id=inp.run_id,
        memory_key=label,
        memory_type="profile",
        value=value,
        char_limit=char_limit,
        if_match_sha256=if_match_sha256,
        source_trace=source_trace or getattr(inp, "source_trace", "") or "",
    )


async def write_section(mset: MemorySetInput) -> Any:
    """memory.set for a profile section, then a re-embed of its current text queued off the
    request: memory.set gives a profile row no inline vector, and the worker's reconcile
    only embeds a section that has none, so without this an edited section would keep the
    vector of its first value."""
    from server.memory.app.profile_search import schedule_reembed_after_write
    from server.memory.app.write import handle_memory_set

    out = await handle_memory_set(mset)
    schedule_reembed_after_write(
        mset.org, (mset.namespace, mset.agent, mset.user_id, mset.session_id, mset.memory_key)
    )
    return out


async def handle_profile_set(input: ProfileSetInput) -> ProfileMutationOutput:
    mset = _to_memory_set_input(
        input,
        label=input.label,
        value=input.value,
        char_limit=input.char_limit,
        if_match_sha256=input.if_match_sha256,
    )
    out = await write_section(mset)
    return ProfileMutationOutput(
        version=out.version,
        memory_id=out.memory_id,
        content_sha256=out.content_sha256,
        namespace=out.namespace,
        label=input.label,
        char_limit=input.char_limit,
        value_length=len(_canonical_json_str(input.value)),
    )


async def write_folded_section(
    *, org: str, namespace: str, user_id: str, label: str, value: str, memory_ids: list[str]
) -> None:
    """Write a consolidation fold's text as the user's `label` section.

    The section is user-scoped (user_id); agent='-' so profile.render's
    per-user fan-out picks it up for every client. The trace names the fold
    so provenance classes the row `derived`, not `asserted`: an LLM's summary
    of a user's working style is an inference. It also names the memories the
    fold read, so `memory.redact` of one of them scrubs this version too."""
    await handle_profile_set(
        ProfileSetInput(
            org=org,
            namespace=namespace,
            agent="-",
            user_id=user_id,
            label=label,
            value=value,
            source_trace=f"profile.fold:{label}:" + ",".join(memory_ids),
        )
    )


def _section_read(input: ProfileAppendInput | ProfileReplaceInput) -> MemoryGetInput:
    """The read of the section a rewrite starts from. `fields` leaves out the reads whose
    answer only a reader is served; every column of the row is still set."""
    return MemoryGetInput(
        org=input.org,
        namespace=input.namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
        run_id=input.run_id,
        memory_key=input.label,
        fields=["value", "content_sha256"],
    )


async def handle_profile_append(input: ProfileAppendInput) -> ProfileMutationOutput:
    """Atomic append: read the current value + sha, concat, set with
    if_match_sha256, retry on conflict. Preserves the existing
    char_limit. Treats a missing section as initial set."""
    from fastapi import HTTPException

    from server.memory.app.handlers import handle_memory_get

    get_input = _section_read(input)

    last_err: Exception | None = None
    for _ in range(settings.memory_profile_cas_max_retries):
        existing = await handle_memory_get(get_input)
        if not existing.found:
            return await handle_profile_set(
                ProfileSetInput(
                    org=input.org,
                    namespace=input.namespace,
                    agent=input.agent,
                    user_id=input.user_id,
                    session_id=input.session_id,
                    run_id=input.run_id,
                    label=input.label,
                    value=input.addition,
                    char_limit=DEFAULT_CHAR_LIMIT,
                )
            )

        if not isinstance(existing.value, str):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "SECTION_NOT_STRING",
                    "message": (
                        f"profile.append requires string-valued sections; "
                        f"section {input.label!r} holds "
                        f"{type(existing.value).__name__}"
                    ),
                },
            )

        new_value = existing.value + input.separator + input.addition
        char_limit = existing.char_limit or DEFAULT_CHAR_LIMIT
        # The get resolves the section under any agent, so the append extends THAT row.
        # Writing under the caller's own agent with the found row's hash would fail every
        # retry (409 "current_sha256=''"), e.g. Codex appending to a section Claude Code wrote.
        found_agent = str(getattr(existing, "agent", "") or "")
        owner = found_agent if found_agent and found_agent != input.agent else ""
        try:
            mset = _to_memory_set_input(
                input.model_copy(update={"agent": owner}) if owner else input,
                label=input.label,
                value=new_value,
                char_limit=char_limit,
                if_match_sha256=existing.content_sha256,
            )
            out = await write_section(mset)
            return ProfileMutationOutput(
                version=out.version,
                memory_id=out.memory_id,
                content_sha256=out.content_sha256,
                namespace=out.namespace,
                label=input.label,
                char_limit=char_limit,
                value_length=len(_canonical_json_str(new_value)),
            )
        except HTTPException as e:
            # Only retry on precondition mismatch — every other 4xx is
            # the caller's bug. Char-limit 422 surfaces to the caller.
            if e.status_code == 409:
                last_err = e
                continue
            raise

    raise last_err if last_err else RuntimeError("append exhausted CAS retries")


async def handle_profile_replace(input: ProfileReplaceInput) -> ProfileMutationOutput:
    """Substring rewrite with CAS. Refuses to no-op when `old` isn't
    in the section (the agent should know what it's editing)."""
    from fastapi import HTTPException

    from server.memory.app.handlers import handle_memory_get

    get_input = _section_read(input)

    last_err: Exception | None = None
    for _ in range(settings.memory_profile_cas_max_retries):
        existing = await handle_memory_get(get_input)
        if not existing.found:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "SECTION_NOT_FOUND",
                    "message": f"profile section {input.label!r} does not exist",
                },
            )
        if not isinstance(existing.value, str):
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "SECTION_NOT_STRING",
                    "message": (
                        f"profile.replace requires string-valued sections; "
                        f"section {input.label!r} holds "
                        f"{type(existing.value).__name__}"
                    ),
                },
            )
        if input.old not in existing.value:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "SUBSTRING_NOT_FOUND",
                    "message": (f"substring {input.old!r} not found in section {input.label!r}"),
                },
            )

        new_value = existing.value.replace(input.old, input.new)
        char_limit = existing.char_limit or DEFAULT_CHAR_LIMIT
        try:
            mset = _to_memory_set_input(
                input,
                label=input.label,
                value=new_value,
                char_limit=char_limit,
                if_match_sha256=existing.content_sha256,
            )
            out = await write_section(mset)
            return ProfileMutationOutput(
                version=out.version,
                memory_id=out.memory_id,
                content_sha256=out.content_sha256,
                namespace=out.namespace,
                label=input.label,
                char_limit=char_limit,
                value_length=len(_canonical_json_str(new_value)),
            )
        except HTTPException as e:
            if e.status_code == 409:
                last_err = e
                continue
            raise

    raise last_err if last_err else RuntimeError("replace exhausted CAS retries")


async def handle_profile_render(input: ProfileRenderInput) -> ProfileRenderOutput:
    """Read every section in (org, namespace), format, return.

    Fan-out: scope='namespace' (default) ignores the calling agent's
    identity and reads section rows written by any agent in the namespace
    — matches the natural user model where a persona authored once via
    the dashboard is visible to every MCP client connecting to that
    namespace. scope='this_agent' keeps the per-agent isolation.

    One statement reads every section. Under `own` and `none`, when the shadow holds a
    label set that carries items, a read of the sets its sections carry comes first
    (`_checked_scope`). The statement scans the namespace by name and applies the label
    condition after the merge, so the render holds the request's store figures back by the
    scope and the org (`request_work.withhold_store_parts_under`), and the sets' read,
    which takes every set of the shadow, by the org (`withhold_store_parts_in`).

    Sections that carry per-item content are served as the request's per-item scope says
    (`per_item_scope.current`): the statement reads every section the caller's per-item
    check admits (`_checked_scope`), under a scope bound for it that serves every such row
    with no collection limit (its label scope loaded under it too), the scope's rows mode
    and its clamp decide which of them are served (`_left_out`, `_refused_sets`), and those
    it leaves out are counted by the documents their label sets carry, under a limit those
    it refuses (`_left_out_keys`).
    The caller's own served sections that carry per-item entries are noted by label
    (`note_own_sections`), and each served row for the run's record of its reads
    (`request_work.note_served_row`).
    """
    from fastapi import HTTPException

    from server.core.ch import get_client as _get_ch

    if input.scope not in ("namespace", "this_agent"):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_SCOPE",
                "message": "scope must be 'namespace' or 'this_agent'",
            },
        )

    ch = _get_ch()
    # Read scope: the profile section is injected ahead of every query, so a namespace-wide
    # render under a one-token-many-users deployment would put every user's folded profile
    # into every user's pack.
    from server.auth.context import current_auth
    from server.identity.domain.read_scope import resolve_read_filters

    rf = resolve_read_filters(
        requested=input.read_scope,
        user_id=input.user_id,
        session_id=input.session_id,
        auth=current_auth(),
    )
    user_clause, params = profile_user_clause(rf.scope, rf.user_id, rf.session_id)
    params["org"] = input.org
    agent_clause = ""
    if input.scope != "namespace":
        agent_clause = "AND agent = {agent:String}"
        params["agent"] = input.agent
    from server.core.ch import own_write_reads
    from server.memory.domain.temporal_sql import served_status_sql

    scope = per_item_scope.current()
    # The label scope and the statement read every per-item row the caller's check admits,
    # whatever rows the request serves and whatever limit clamps it, so the request counts
    # the sections left out below and nothing else; a read that fails names no count.
    every_row = replace(scope, rows=Rows.ADMITTED, clamp=frozenset())
    with per_item_scope.counting():
        with per_item_scope.bound(every_row):
            label = await _checked_scope(
                ch, input.org, input.namespace, f"{agent_clause} {user_clause}", params
            )
            await request_work.withhold_store_parts_under(input.org, label)
            # The section a call ago appended to.
            with own_write_reads():
                rows = await ch.query_all(
                    f"""
            SELECT memory_key, agent, value, char_limit, updated_at,
                   memory_id, namespace, actor, label_set_id, reach_removed
            FROM loom.memory FINAL
            WHERE org = {{org:String}}
              AND {label_scope.namespaces_sql(label, params, table=_MEMORY)}
              {agent_clause}
              {user_clause}
              -- FINAL collapses only the keys holding a profile version, found without
              -- FINAL (whose exact mode widens the memory_type index to every key range
              -- a kept granule overlaps), by the namespace names alone; every head served
              -- below is one of them.
              AND (agent, user_id, session_id, memory_key) IN (
                  SELECT agent, user_id, session_id, memory_key
                  FROM loom.memory
                  WHERE org = {{org:String}}
                    AND {label_scope.key_sql(label, params, table=_MEMORY)}
                    {agent_clause}
                    {user_clause}
                    AND memory_type = 'profile'
              )
              AND memory_type = 'profile'
              AND tombstoned_at IS NULL
              -- a head scrubbed by memory.redact reads as no section, not as its marker
              AND redacted_at IS NULL
              -- rendered into packs and prompts; a high section is readable by key only
              AND sensitivity != 'high'
              AND (expires_at IS NULL OR expires_at > now())
              AND {served_status_sql()}
            ORDER BY memory_key, agent
            """,
                    params=params,
                )
        # Under the request's own clamp, which `every_row` drops.
        refused, refused_mirrors = await _refused_sets(input.org, label)

    served: list[dict[str, Any]] = []
    left_out: list[dict[str, Any]] = []
    for r in rows:
        (left_out if _left_out(r, label, scope, refused) else served).append(r)

    # Apply label filter if provided. Order = caller's label order (so
    # the caller can pin layout); else alphabetical (SDK default).
    if input.labels is not None:
        by_label = {str(r["memory_key"]): r for r in served}
        served = [by_label[lbl] for lbl in input.labels if lbl in by_label]
        # A section the call did not ask for was never going to be served.
        asked = set(input.labels)
        left_out = [r for r in left_out if r["memory_key"] in asked]
    else:
        served.sort(key=lambda r: str(r["memory_key"]))
    # Under `admitted` a section is left out for the documents a limit refuses alone, and
    # nothing is counted when those could not be read: the answer names no count then
    # (`_refused_sets`).
    if left_out and scope.counts and refused_mirrors is not None:
        counted = refused_mirrors if scope.rows is Rows.ADMITTED else None
        per_item_scope.note_left_out(await _left_out_keys(input.org, left_out, counted))
    per_item_scope.note_own_sections(
        str(r["memory_key"])
        for r in served
        if scope.own_actor and r["actor"] == scope.own_actor and _carries_items(r, label)
    )
    for r in served:
        request_work.note_served_row(
            str(r["namespace"]),
            label_set_id=r["label_set_id"],
            reach_removed=r["reach_removed"],
        )

    sections = [(str(r["memory_key"]), _section_value(r.get("value"))) for r in served]
    rendered = _render_sections(sections, input.format)

    return ProfileRenderOutput(
        rendered=rendered,
        section_count=len(sections),
        total_chars=len(rendered),
        labels=[lbl for lbl, _ in sections],
    )


async def _checked_scope(
    ch: Any, org: str, namespace: str, filters: str, params: Mapping[str, Any]
) -> LabelScope:
    """The label scope of a render of `namespace`. Under `own` and `none` the request's
    scope would count the documents of every set of the shadow that carries items, not
    those of the sections the render leaves out: the scope is loaded under
    `per_item_scope.checking_rows` for the label sets the shadow's profile rows carry
    (`_section_sets`), which reads every section the check admits and counts nothing, and
    `_left_out` then applies the rows mode. Any other scope loads as bound, and so does a
    render whose shadow holds no set that carries items (`_shadow_carries_items`)."""
    scope = per_item_scope.current()
    if (
        scope.items is Items.ADMITTED
        or not scope.counts
        or not await _shadow_carries_items(org, namespace)
    ):
        return await label_scope.scope(org, [namespace])
    # The sets' read takes every set of the shadow whatever the caller reads, and the scope
    # below is loaded for the sets it finds, so the org check decides the hold.
    await request_work.withhold_store_parts_in(org)
    sets = await _section_sets(ch, org, namespace, filters, params)
    if sets is not None and not sets:
        return await label_scope.scope(org, [namespace])
    with per_item_scope.checking_rows(sets):
        return await label_scope.scope(org, [namespace])


async def _shadow_carries_items(org: str, namespace: str) -> bool:
    """Whether a label set of `namespace`'s shadow carries items, from the sets the scope's
    load reads too (`namespace_labels.shadow_sets`): a shadow with none has nothing to
    check, nor has any shadow under a `none` ceiling. True when they cannot be read, so the
    load decides as it does on unreadable label state."""
    from server.auth import namespace_labels

    if not label_scope.lets_in_per_item():
        return False
    shadow = naming.shadow_of(namespace)
    try:
        held = (await namespace_labels.shadow_sets(org, [shadow]))[shadow]
    except Exception:  # noqa: BLE001 — the scope's load reads the sets again and reports a failure itself
        return True
    return any(s.item_set_id for s in held.sets)


async def _section_sets(
    ch: Any, org: str, namespace: str, filters: str, params: Mapping[str, Any]
) -> frozenset[tuple[str, int]] | None:
    """The label sets the profile rows of `namespace`'s shadow carry, of the agents and
    users the render's `filters` read: older versions' too, so no set of a section the
    render's statement reads is missing, a section a call ago wrote included. None past
    `SHADOW_IDS_BOUND_MAX` sets, which the statement does not read whole: the load then
    checks every set, with its own cap in id order and its count of the rest."""
    from server.core.ch import own_write_reads

    shadow = naming.shadow_of(namespace)
    bound = label_scope.SHADOW_IDS_BOUND_MAX
    with own_write_reads():
        rows = await ch.query_all(
            f"""
            SELECT DISTINCT label_set_id
            FROM loom.memory
            WHERE org = {{org:String}}
              AND namespace = {{shadow:String}}
              {filters}
              AND memory_type = 'profile'
              AND label_set_id != 0
            LIMIT {{sets:UInt32}}
            """,
            params={**params, "shadow": shadow, "sets": bound},
        )
    if len(rows) >= bound:
        return None
    return frozenset((shadow, i) for r in rows if (i := int(r.get("label_set_id") or 0)))


async def _refused_sets(
    org: str, label: LabelScope
) -> tuple[frozenset[tuple[str, int]], frozenset[str] | None]:
    """The (shadow, label set) of the scope's `per_item` sets that carry an item whose
    collection's limit the request's clamp refuses the caller, and the mirrors of those
    items, the limits that refuse them named on the request's answer (`note_clamped`):
    decided by the sets the caller reads, never by the sections found. Reads nothing under
    a scope no limit clamps. A failed read of the sets' items or of the limits refuses
    every one of those sets, answers None for the mirrors, marks the answer the server's
    and names no count (`note_uncounted`), as a failed item check does. The mark reaches
    the request whatever private work the render runs in, as a stack's or a pack's does
    under a plan that binds a mirror (`fail_closed.keeping_unverified`)."""
    if not per_item_scope.current().clamp:
        return frozenset(), frozenset()
    sets = [(shadow, s) for shadow, ids in label.per_item.items() for s in ids]
    with keeping_unverified():
        try:
            carried = await labels.items_of_sets(org, sets)
            refused = await item_check.refused_mirrors(
                org, {i.mirror for _, items in carried.values() for i in items}
            )
        except Exception as e:  # noqa: BLE001 — an unread limit refuses the sets, never the render
            log.warning(
                "profile.render: per-item sets of org %s unchecked against their limits: %s",
                log_value(org),
                error_summary(e),
            )
            note_answered_unverified()
            per_item_scope.note_uncounted()
            return frozenset(sets), None
    for limit in sorted(set(refused.values())):
        per_item_scope.note_clamped(limit)
    refused_sets = frozenset(
        pair for pair, (_, items) in carried.items() if any(i.mirror in refused for i in items)
    )
    return refused_sets, frozenset(refused)


def _left_out(
    row: Mapping[str, Any],
    label: LabelScope,
    scope: PerItemScope,
    refused: Container[tuple[str, int]],
) -> bool:
    """Whether the request's per-item scope leaves out `row`, a section read under every
    per-item row the caller's check admits with no collection limit: one whose label set
    carries items (`_carries_items`), which `none` never serves, `own` serves only where
    the caller wrote it, and `admitted` serves unless the set is one of `refused` and
    another writer wrote it, as `label_scope.admits` keeps rows under those modes and the
    sets a limit lets the reader read on their own rows alone."""
    if not _carries_items(row, label):
        return False
    if scope.rows is Rows.ADMITTED and _set_of(row) not in refused:
        return False
    return scope.rows is Rows.NONE or not scope.own_actor or row.get("actor") != scope.own_actor


def _carries_items(row: Mapping[str, Any], label: LabelScope) -> bool:
    """Whether `row`'s label set carries items: one of its shadow's `LabelScope.per_item`
    sets. A render's scope is loaded under no collection limit, so it holds no set read on
    the reader's own rows alone (`own_only`)."""
    shadow, set_id = _set_of(row)
    return set_id in label.per_item.get(shadow, ())


def _set_of(row: Mapping[str, Any]) -> tuple[str, int]:
    """The (shadow, label set) of a section."""
    return str(row.get("namespace") or ""), int(row.get("label_set_id") or 0)


async def _left_out_keys(
    org: str, rows: Sequence[Mapping[str, Any]], refused: Container[str] | None
) -> set[Hashable]:
    """What the sections `rows` left out count as: each document their label sets carry,
    those of the `refused` mirrors alone unless it is None, as a memory read under a limit
    counts the documents the limit refuses, under the key every read counts a left-out
    document by (`per_item_scope.left_out_key`), so a document counts once whether a
    section, another memory or its copy that carries it was left out. A failed read of the
    sets' items counts none and names no count (`note_uncounted`)."""
    try:
        carried = await labels.items_of_sets(org, {_set_of(r) for r in rows})
    except Exception as e:  # noqa: BLE001 — an unread count names no count, never fails the render
        log.warning(
            "profile.render: documents of left-out sections of org %s uncounted: %s",
            log_value(org),
            error_summary(e),
        )
        per_item_scope.note_uncounted()
        return set()
    return {
        per_item_scope.left_out_key(i.mirror, i.source_uri)
        for _, items in carried.values()
        for i in items
        if refused is None or i.mirror in refused
    }


def _section_value(raw: Any) -> str:
    """A section's stored value as the text it renders: memory.value is canonical JSON, a
    string decoded to the bare text and anything else written back as JSON."""
    try:
        parsed = json.loads(raw) if raw else ""
        return parsed if isinstance(parsed, str) else json.dumps(parsed)
    except (TypeError, ValueError):
        return str(raw or "")


def _render_sections(sections: list[tuple[str, str]], fmt: str) -> str:
    if fmt == "markdown":
        return "\n\n".join(f"## {lbl}\n{val}" for lbl, val in sections)
    # Escaped like every recalled value, so a section cannot close its own tag.
    return "\n".join(
        f'<section label="{escape(lbl, quote=True)}">{escape_data(val)}</section>'
        for lbl, val in sections
    )


# Every op whose response carries the caller's profile sections: `loom_activate` (the typed
# "use loom"), `profile.render` (the SDK's system_prompt), `profile.structured` (a chat
# bot's structured profile), `context.pack` (the plugin's session-start primer, profile
# section by default) and `mcp.initialize` (the handshake's instructions inline the primer).
# Counting fewer would tell a plugin user their profile was "not yet read by any AI client"
# while every session began with it.
PROFILE_READ_OPERATIONS: frozenset[str] = frozenset(
    {"loom_activate", "profile.render", "profile.structured", "context.pack", "mcp.initialize"}
)


async def handle_profile_activity(
    input: ProfileActivityInput,
) -> ProfileActivityOutput:
    from fastapi import HTTPException

    from server.core.ch import get_client as _get_ch

    days = max(1, min(30, input.lookback_days))
    ch = _get_ch()
    scope: dict[str, Any] = {"org": input.org, "ns": input.namespace, "days": days}
    try:
        # A call filed here through a row the caller may not read counts only for a caller
        # that row is served to (`event_reads.served_labels`).
        labels = await served_labels(
            input.org,
            "org = {org:String} AND namespace = {ns:String}"
            " AND ts >= now() - toIntervalDay({days:UInt32})",
            scope,
            ch=ch,
        )
        rows = await ch.query_all(
            (
                """
            SELECT
              agent AS agent,
              max(ts) AS last_ts,
              count() AS n,
              groupUniqArray(operation) AS ops
            FROM {masked_events}
            WHERE org = {org:String}
              AND namespace = {ns:String}
              AND operation IN ({ops:Array(String)})
              AND success = true
              AND ts >= now() - toIntervalDay({days:UInt32})
              AND agent != 'loom-ui'
            GROUP BY agent
            ORDER BY last_ts DESC
            LIMIT 20
            """
            ).replace("{masked_events}", MASKED_EVENTS),
            params={**scope, **labels, "ops": sorted(PROFILE_READ_OPERATIONS)},
        )
    except Exception as e:
        # 503 not 500 so the dashboard degrades gracefully on a CH failure. The driver's
        # text can carry the statement or the server's address: logged only.
        log.warning("profile.activity: the agent_events read failed: %s: %s", type(e).__name__, e)
        raise HTTPException(
            status_code=503,
            detail={
                "code": "ACTIVITY_UNAVAILABLE",
                "message": f"the agent_events read failed ({caller_text(e)}); retry",
            },
        ) from e

    entries: list[ProfileActivityEntry] = []
    for r in rows:
        ts = r.get("last_ts")
        if ts is not None and hasattr(ts, "isoformat"):
            ts_str = ts.isoformat()
        else:
            ts_str = str(ts) if ts is not None else ""
        entries.append(
            ProfileActivityEntry(
                agent=str(r.get("agent") or ""),
                last_activated_at=ts_str,
                event_count=int(r.get("n") or 0),
                operations=sorted(str(o) for o in (r.get("ops") or []) if o),
            )
        )
    return ProfileActivityOutput(entries=entries)
