"""memory.grant and memory.revoke, and the read filter that holds a row back.

A grant or a revoke writes a new version of the memory whose value and content
hash stay as they are, then re-emits the embedding rows at that version so the
next search sees the lists. A grant by tag leaves an open row unchanged. A
revoke on an open row records the principal on `denied`. The audit row names
the key or the tag and the principal.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from contextvars import ContextVar
from typing import Any

from server.core.errors import NotFoundError, ValidationError
from server.core.read_envelope import Coverage, coverage_withhold
from server.memory.api.models_ask import MemoryAskOutput
from server.memory.api.models_search import MemorySearchOutput
from server.memory.domain.memory_readers import (
    DENIED_MIGRATION,
    READERS_MIGRATION,
    blocks,
    caller_is_shared,
    caller_principals,
    can_change,
    declared_principals,
    denied_of,
    install_principal_resolver,
    install_shared_caller,
    kept_caller,
    normalize_readers,
    plan_reader_edit,
    readers_of,
    token_principals,
)
from server.memory.domain.memory_types import is_embedded

log = logging.getLogger(__name__)

_withheld: ContextVar[int] = ContextVar("memory_readers_withheld", default=0)
_TAG_CAP = 200


def reset_withheld() -> None:
    """Start a read's withheld count at zero."""
    _withheld.set(0)


def note_withheld(n: int) -> None:
    if n > 0:
        _withheld.set(_withheld.get() + n)


def withheld_now() -> int:
    return _withheld.get()


def stamp_coverage(coverage: Coverage | None, n: int) -> Coverage | None:
    """`coverage` plus `n` rows held back for `readers`. None stays None when
    `n` is zero, so an answer that held nothing back keeps its shape."""
    if n <= 0:
        return coverage
    if coverage is None:
        coverage = Coverage(complete=True, summary="")
    coverage_withhold(coverage, "readers", n)
    return coverage


async def handle_memory_grant(input: Any) -> Any:
    return await _change(input, grant=True)


async def handle_memory_revoke(input: Any) -> Any:
    return await _change(input, grant=False)


def readers_audit_subject(input: Any, response: Any) -> dict[str, Any]:
    """The audit subject: the key or the tag, the principal, and the list the
    call left, in clear so a later read can say who could read the memory."""
    if isinstance(response, dict):
        body = response
    elif hasattr(response, "model_dump"):
        body = response.model_dump()
    else:
        body = {}
    return {
        "memory_key": input.memory_key,
        "tag": input.tag,
        "principal": input.principal,
        "updated": int(body.get("updated") or 0),
        "skipped": int(body.get("skipped") or 0),
        "denied": int(body.get("denied") or 0),
        "readers": list(body.get("readers") or []),
    }


async def _change(input: Any, *, grant: bool) -> Any:
    from server.memory.api.models_readers import MemoryReadersOutput
    from server.memory.store.reads import get_by_key_for_write, get_shared_by_key

    principal = _principal(input.principal)
    principals = caller_principals(input.user_id)
    shared = caller_is_shared(input.user_id)
    rows = await _rows(input, principals, shared, get_by_key_for_write, get_shared_by_key)
    if input.memory_key and (
        not rows
        or not can_change(readers_of(rows[0]), principals, rows[0].user_id, shared_caller=shared)
    ):
        raise NotFoundError("memory not found")
    writes: list[tuple[Any, list[str], list[str]]] = []
    skipped = 0
    denied_rows = 0
    keep = kept_caller(principals)
    by_tag = input.tag is not None
    for row in rows:
        if not can_change(readers_of(row), principals, row.user_id, shared_caller=shared):
            continue
        try:
            edit = plan_reader_edit(
                readers_of(row),
                denied_of(row),
                principal,
                row.user_id,
                grant=grant,
                by_tag=by_tag,
                narrow=bool(input.narrow),
                keep=keep,
            )
        except ValueError as exc:
            field = "denied" if str(exc).startswith("denied") else "readers"
            raise ValidationError(str(exc), field=field) from exc
        if edit is None:
            continue
        if edit.effect == "skip":
            skipped += 1
            continue
        writes.append((row, edit.readers, edit.denied))
        if edit.effect == "deny":
            denied_rows += 1
    if not writes:
        only = readers_of(rows[0]) if len(rows) == 1 else []
        return MemoryReadersOutput(
            updated=0, skipped=skipped, denied=denied_rows, readers=only, memory_keys=[]
        )
    if any(barred for _row, _readers, barred in writes):
        await _fleet(DENIED_MIGRATION)
    elif any(nxt for _row, nxt, _barred in writes):
        await _fleet()
    keys: list[str] = []
    for row, nxt, barred in writes:
        await _write_readers(row, nxt, barred)
        keys.append(row.memory_key)
    shown = writes[0][1] if input.memory_key else []
    return MemoryReadersOutput(
        updated=len(writes),
        skipped=skipped,
        denied=denied_rows,
        readers=shown,
        memory_keys=keys,
    )


def _principal(value: str) -> str:
    try:
        parsed = normalize_readers([value])
    except ValueError as exc:
        raise ValidationError(str(exc), field="principal") from exc
    if len(parsed) != 1:
        raise ValidationError("principal is one id", field="principal")
    return parsed[0]


async def gate_readers(rows: Iterable[Any]) -> None:
    """Refuse a write that stores a non-empty reader list until every live server
    has the column. An empty list keeps today's reach, so it does not wait."""
    if any(_listed(row) for row in rows):
        await _fleet()


def _listed(row: Any) -> bool:
    raw = row.get("readers") if isinstance(row, dict) else getattr(row, "readers", None)
    return bool(raw)


async def _fleet(migration: int = READERS_MIGRATION) -> None:
    from server.auth.machines import require_fleet_cached

    await require_fleet_cached(migration)


async def _rows(
    input: Any, principals: frozenset[str], shared_caller: bool, by_key: Any, shared: Any
) -> list[Any]:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store.rows import Identity

    if input.memory_key:
        identity = Identity(
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            user_id=input.user_id,
            session_id=input.session_id,
        )
        row = await by_key(identity, input.memory_key, scope=WHOLE_NAMESPACE)
        if row is not None and row.tombstoned_at is None:
            return [row]
        other = await shared(
            input.org,
            input.namespace,
            input.memory_key,
            principals,
            agent=input.agent,
        )
        if other is not None and other.tombstoned_at is None:
            return [other]
        return []
    return await _tagged(input, principals, shared_caller)


async def _tagged(input: Any, principals: frozenset[str], shared_caller: bool) -> list[Any]:
    from server.core.ch import get_client
    from server.memory.store.rows import _hydrate
    from server.memory.store.sql import _MEMORY_FINAL_PROJECTION

    params: dict[str, Any] = {"org": input.org, "ns": input.namespace, "tag": input.tag}
    agent = ""
    if input.agent not in ("", "*"):
        agent = " AND agent = {agent:String}"
        params["agent"] = input.agent
    rows = await get_client().query_all(
        f"""{_MEMORY_FINAL_PROJECTION}
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND has(tags, {{tag:String}}) AND tombstoned_at IS NULL
          {agent}
        LIMIT {{lim:UInt32}}
        """,
        params={**params, "lim": _TAG_CAP + 1},
    )
    if len(rows) > _TAG_CAP:
        raise ValidationError(f"more than {_TAG_CAP} memories carry this tag; name a memory_key")
    admitted = []
    for raw in rows:
        row = _hydrate(raw)
        if can_change(readers_of(row), principals, row.user_id, shared_caller=shared_caller):
            admitted.append(row)
    return admitted


async def _write_readers(row: Any, readers: list[str], denied: list[str]) -> None:
    from server.core.ch import get_client
    from server.memory.store.embeddings import reemit_embedding_rows_for_keys
    from server.memory.store.lifecycle import insert_versions_over_heads
    from server.memory.store.rows import build_memory_version_row, identity_key, version_over

    version = version_over(row)
    stored = build_memory_version_row(
        row,
        version=version,
        readers=list(readers),
        denied=list(denied),
        content_sha256=row.content_sha256,
    )
    await insert_versions_over_heads([stored], [row], ch=get_client(), exact=True)
    if not is_embedded(row.memory_type, row.sensitivity):
        return
    from server.memory.domain.redaction_lineage import is_content_hash

    key = identity_key(row)
    sha = str(row.content_sha256 or "")
    await reemit_embedding_rows_for_keys(
        [(key, {"readers": list(readers), "denied": list(denied), "version": version})],
        ch=get_client(),
        of_content={key: sha} if is_content_hash(sha) else None,
    )


async def withheld_in_scope(
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
) -> int:
    """How many live rows of this identity the reader list holds back. A failure
    leaves the count at zero: the read already left the rows out."""
    from server.core.ch import get_client

    principals = caller_principals(user_id)
    params: dict[str, Any] = {
        "org": org,
        "ns": namespace,
        "reader_ids": list(principals),
    }
    where = [
        "org = {org:String}",
        "namespace = {ns:String}",
        "tombstoned_at IS NULL",
        "("
        "(notEmpty(readers) AND NOT hasAny(readers, {reader_ids:Array(String)}))"
        " OR (empty(readers) AND hasAny(denied, {reader_ids:Array(String)}))"
        ")",
    ]
    if agent not in ("", "*"):
        where.append("agent = {agent:String}")
        params["agent"] = agent
    if user_id not in ("", "*"):
        where.append("user_id = {uid:String}")
        params["uid"] = user_id
    if session_id not in ("", "*"):
        where.append("session_id = {sid:String}")
        params["sid"] = session_id
    try:
        row = await get_client().query_one(
            f"SELECT count() AS n FROM loom.memory FINAL WHERE {' AND '.join(where)}",
            params=params,
        )
    except Exception as exc:  # noqa: BLE001 — a coverage count must not fail the read
        log.warning("readers withheld count failed: %s", type(exc).__name__)
        return 0
    return int(row["n"]) if row else 0


async def hold_search(search_input: Any, out: MemorySearchOutput) -> MemorySearchOutput:
    """Drop hits the caller cannot read and count them. Ask reads the same
    count from `withheld_now`."""
    principals = caller_principals(getattr(search_input, "user_id", None))
    dropped = 0
    for name in ("results", "taken_up_results", "private_results"):
        hits = list(getattr(out, name, None) or [])
        if not hits:
            continue
        kept, n = await _keep_hits(getattr(search_input, "org", ""), hits, principals)
        dropped += n
        setattr(out, name, kept)
    if dropped:
        note_withheld(dropped)
    return out


async def hold_ask(ask_input: Any, out: MemoryAskOutput) -> MemoryAskOutput:
    """Drop any hit that reached the ask after search, and put the withheld
    count on the answer when there is one."""
    principals = caller_principals(getattr(ask_input, "user_id", None))
    hits = list(out.results or [])
    kept, dropped = await _keep_hits(ask_input.org, hits, principals)
    if dropped:
        note_withheld(dropped)
        removed = {hit.memory_key for hit in hits} - {hit.memory_key for hit in kept}
        out.results = kept
        if out.memory_key_versions and len(out.memory_key_versions) == len(out.memory_keys):
            paired = [
                (key, ver)
                for key, ver in zip(out.memory_keys, out.memory_key_versions, strict=True)
                if key not in removed
            ]
            out.memory_keys = [key for key, _ver in paired]
            out.memory_key_versions = [ver for _key, ver in paired]
        else:
            out.memory_keys = [key for key in out.memory_keys if key not in removed]
    out.coverage = stamp_coverage(out.coverage, withheld_now())
    return out


async def _keep_hits(
    org: str, hits: Sequence[Any], principals: frozenset[str]
) -> tuple[list[Any], int]:
    table = await _reader_table(org, hits)
    kept: list[Any] = []
    dropped = 0
    for hit in hits:
        if _hit_blocked(hit, table, principals):
            dropped += 1
            continue
        kept.append(hit)
    return kept, dropped


def _hit_key(hit: Any) -> str:
    parent = str(getattr(hit, "parent_memory_key", "") or "")
    if parent:
        return parent
    return str(getattr(hit, "memory_key", "") or "")


def _hit_blocked(
    hit: Any, table: dict[tuple[str, str], list[dict[str, Any]]], principals: frozenset[str]
) -> bool:
    key = _hit_key(hit)
    if not key:
        return False
    namespace = str(getattr(hit, "namespace", "") or "")
    rows = table.get((namespace, key), [])
    if not rows:
        return False
    # A lookup that failed holds the hit back. The marker names no real row.
    if any(row.get("blocked") for row in rows):
        return True
    user = str(getattr(hit, "user_id", "") or "")
    agent = str(getattr(hit, "agent", "") or "")
    if user:
        matched = [
            row for row in rows if row["user_id"] == user and (not agent or row["agent"] == agent)
        ]
        if not matched:
            matched = [row for row in rows if row["user_id"] == user]
        if not matched:
            return False
        return any(blocks(row["readers"], principals, row.get("denied")) for row in matched)
    return any(blocks(row["readers"], principals, row.get("denied")) for row in rows)


async def _reader_table(
    org: str, hits: Iterable[Any]
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    from server.core.ch import get_client

    by_ns: dict[str, set[str]] = {}
    for hit in hits:
        key = _hit_key(hit)
        namespace = str(getattr(hit, "namespace", "") or "")
        if key and namespace:
            by_ns.setdefault(namespace, set()).add(key)
    table: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if not org or not by_ns:
        return table
    client = get_client()
    for namespace, keys in by_ns.items():
        try:
            found = await client.query_all(
                """
                SELECT namespace, memory_key, agent, user_id, readers, denied
                FROM loom.memory FINAL
                WHERE org = {org:String} AND namespace = {ns:String}
                  AND memory_key IN {keys:Array(String)}
                  AND tombstoned_at IS NULL
                """,
                params={"org": org, "ns": namespace, "keys": list(keys)},
            )
        except Exception as exc:  # noqa: BLE001 — a failed check holds the hits back
            log.warning("readers lookup failed: %s", type(exc).__name__)
            for key in keys:
                table[(namespace, key)] = [
                    {"blocked": True, "agent": "", "user_id": "", "readers": [], "denied": []}
                ]
            continue
        for row in found:
            table.setdefault((str(row["namespace"]), str(row["memory_key"])), []).append(
                {
                    "agent": str(row.get("agent") or ""),
                    "user_id": str(row.get("user_id") or ""),
                    "readers": list(row.get("readers") or []),
                    "denied": list(row.get("denied") or []),
                }
            )
    return table


def _principal_resolver(declared_user_id: str | None) -> frozenset[str]:
    """Lite and a server that is not requiring a token trust the declared user.
    A required token uses its subject, never the body's user id."""
    from server.auth.context import current_auth
    from server.settings import settings

    auth = current_auth()
    if settings.storage != "chdb" and settings.auth_actually_required() and auth is not None:
        return token_principals(auth.subject, auth.read_user_id, auth.agent_principal)
    return declared_principals(declared_user_id)


def _caller_is_shared(declared_user_id: str | None) -> bool:
    """The shared identity, by the same trust rule as `_principal_resolver`.

    A required token is shared when its pin is the shared identity, or when it
    has no pin and is a service account. A pin to a person is that person, so
    a body `user_id` of `-` does not make the call shared.
    """
    from server.auth.context import current_auth
    from server.settings import settings

    auth = current_auth()
    if settings.storage != "chdb" and settings.auth_actually_required() and auth is not None:
        pinned = (auth.read_user_id or "").strip()
        if pinned == "-":
            return True
        if pinned:
            return False
        return bool(auth.is_service_account)
    return (declared_user_id or "").strip() in {"", "-"}


install_principal_resolver(_principal_resolver)
install_shared_caller(_caller_is_shared)
