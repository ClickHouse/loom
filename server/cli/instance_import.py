"""`loom instance import`: a consolidation bundle into this deployment, by a reviewed plan.

The plan (`instance_plan`) is computed against the target as it is now and refused while it
has problems; `--apply` takes the digest the dry run printed and refuses a plan that has
changed since. Apply then writes, in order: the refusals (blacklist), each created
namespace (an audit row naming its source first, so a run that stops part way is resumed,
then the namespace row), types and groups, grants under the mapped subjects, memories and
documents. A created namespace receives its memories as a restore does (every column,
`source_class=imported`, the importing command as `actor`); a merged one through
`memory.bulk_set`, with its admission. Documents go through `knowledge.upsert` with their
originals, so the target's embedder embeds them; memories are embedded by the embedding
worker's next full pass. A rerun skips what landed: memory ids the namespace has had,
documents whose source_uri already holds the same content.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from server.cli.instance_bundle import Bundle
from server.cli.instance_export import stream_rows
from server.cli.instance_plan import MapFile, NsDecision, Plan, TargetOrg, is_account, plan

_ACTOR = "process:cli:instance"
LANDED_EVENT = "instance.import"
_BATCH = 500
# Settings that name the source's own services or rows: cleared, the target's owners set
# them again.
_CLEARED = {"rerank_endpoint": "", "classify_endpoint": "", "released_aliases": []}
_CLEARED_STR = ("budget_alert_inbox",)


def source_key(bundle: Bundle, org: str, namespace: str) -> str:
    return f"{bundle.manifest['source']['deployment_id']}/{org}/{namespace}"


async def load_target(
    ch: Any, target_orgs: Iterable[str]
) -> tuple[dict[str, TargetOrg], dict[str, list[str]]]:
    """Each target org's state the plan reads, and every account on the deployment by
    lower-cased email (contact or linked single sign-on)."""
    orgs = sorted(set(target_orgs))
    p = {"orgs": orgs}
    rows = await ch.query_all(
        "SELECT org, namespace, kind, active, owner_email, password_hash != '' AS password_hash, "
        "released_aliases FROM loom.namespaces FINAL WHERE org IN {orgs:Array(String)}",
        params=p,
    )
    grants = await ch.query_all(
        "SELECT DISTINCT org, subject FROM loom.namespace_grants FINAL "
        "WHERE org IN {orgs:Array(String)} AND revoked_at IS NULL AND status = 'active'",
        params=p,
    )
    groups = await ch.query_all(
        "SELECT org, group_id FROM loom.principal_groups FINAL "
        "WHERE org IN {orgs:Array(String)} AND NOT deleted",
        params=p,
    )
    landed = await ch.query_all(
        "SELECT DISTINCT org, namespace, JSONExtractString(subject, 'source') AS source "
        "FROM loom.audit_log WHERE org IN {orgs:Array(String)} "
        "AND event_type = {event:String}",
        params={**p, "event": LANDED_EVENT},
    )
    out: dict[str, TargetOrg] = {}
    for org in orgs:
        mine = [r for r in rows if r["org"] == org]
        names: dict[str, Mapping[str, Any]] = {str(r["namespace"]): r for r in mine}
        for r in mine:  # a released alias still redirects to its account
            for alias in r.get("released_aliases") or []:
                names.setdefault(str(alias), {"kind": "alias", "active": False})
        out[org] = TargetOrg(
            namespaces=names,
            subjects=frozenset(
                {str(r["namespace"]) for r in mine if is_account(r)}
                | {str(g["subject"]) for g in grants if g["org"] == org}
                | {str(r["owner_email"]) for r in mine if r.get("owner_email")}
            ),
            groups=frozenset(str(g["group_id"]) for g in groups if g["org"] == org),
            landed=frozenset(
                (str(r["namespace"]), str(r["source"])) for r in landed if r["org"] == org
            ),
        )
    signs_in: dict[str, list[str]] = {}
    async for r in stream_rows(
        ch,
        "SELECT lower(contact_email) AS email, org, namespace FROM loom.namespaces FINAL "
        "WHERE contact_email != '' AND owner_email = namespace AND active "
        "UNION ALL SELECT lower(email), org, namespace FROM loom.sso_links FINAL WHERE linked = 1",
        {},
    ):
        signs_in.setdefault(str(r["email"]), []).append(f"{r['org']}/{r['namespace']}")
    return out, signs_in


def build_plan(
    bundle: Bundle,
    rules: MapFile,
    targets: Mapping[str, TargetOrg],
    signs_in: Mapping[str, list[str]],
) -> Plan:
    rows = list(bundle.records("namespaces"))
    selected: dict[str, list[str]] = bundle.manifest["namespaces"]
    subjects: dict[str, set[str]] = {}
    for g in bundle.records("grants"):
        subjects.setdefault(str(g["org"]), set()).add(str(g["subject"]))
    for r in rows:
        if not is_account(r) and r.get("owner_email"):
            subjects.setdefault(str(r["org"]), set()).add(str(r["owner_email"]))
    for g in bundle.records("groups"):
        subjects.setdefault(str(g["org"]), set()).update(str(m) for m in g.get("members") or [])
    return plan(
        source=bundle.manifest["source"]["deployment_id"],
        rules=rules,
        namespace_rows=rows,
        selected=selected,
        grant_subjects=subjects,
        revoked={str(r["subject"]) for r in bundle.records("revoked")},
        targets=targets,
        signs_in=signs_in,
    )


async def _columns(ch: Any, table: str) -> dict[str, str]:
    rows = await ch.query_all(
        "SELECT name, type FROM system.columns WHERE database = 'loom' AND table = {t:String} "
        "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS')",
        params={"t": table},
    )
    return {str(r["name"]): str(r["type"]) for r in rows}


async def _typed(ch: Any, table: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bundle rows (JSON values) as the typed insert takes them: the columns this
    deployment's table has, each DateTime read back from its ISO text."""
    types = await _columns(ch, table)
    out = []
    for r in rows:
        row = {}
        for c, t in types.items():
            if c not in r:
                continue
            v = r[c]
            if "DateTime" in t and isinstance(v, str):
                v = datetime.fromisoformat(v)
            row[c] = v
        out.append(row)
    return out


class _Run:
    """One apply: the plan, the bundle and what was written, for the receipt."""

    def __init__(self, ch: Any, bundle: Bundle, p: Plan, targets: Mapping[str, TargetOrg]) -> None:
        from server.core.datetimes import naive_utc_now_seconds
        from server.memory.app.provenance import writer_actor

        self.ch = ch
        self.bundle = bundle
        self.plan = p
        self.targets = targets
        self.actor = writer_actor(fallback=_ACTOR)
        self.subjects = p.subject_map()
        self.version = time.time_ns()
        self.now = naive_utc_now_seconds()
        self.revoked = {str(r["subject"]) for r in bundle.records("revoked")}
        self.counts: dict[str, dict[str, int]] = {}

    def next_version(self) -> int:
        self.version += 1
        return self.version

    def count(self, d: NsDecision, what: str, n: int = 1) -> None:
        per = self.counts.setdefault(f"{d.target_org}/{d.target}", {})
        per[what] = per.get(what, 0) + n

    def subject(self, org: str, s: str) -> str | None:
        """The target subject of source subject `s`: mapped, or `s` itself when the plan
        did not decide it (an id the identity tuple carries); None when dropped."""
        return self.subjects.get((org, s), s)


async def _blacklist(run: _Run) -> None:
    """The source's refusals, before any content: an org's and its namespaces' land in the
    target org, a deployment-wide one is narrowed to each target org."""
    from server.memory.api.models_blacklist import BlacklistAddInput
    from server.memory.app import blacklist

    ns_map = run.plan.namespace_map()
    for b in run.bundle.records("blacklist"):
        orgs = [b["org"]] if b["org"] != "*" else sorted(run.plan.orgs)
        for org in orgs:
            if org not in run.plan.orgs:
                continue
            target_org = run.plan.orgs[org]
            if b["scope"] == "namespace":
                d = ns_map.get((org, str(b["namespace"])))
                if d is None or d.action == "skip":
                    continue
                scope, namespace = "namespace", d.target
            else:
                scope, namespace = "org", "*"
            # One id per source pattern and target org: a rerun writes the same row again.
            pid = uuid.uuid5(uuid.UUID(str(b["pattern_id"])), target_org)
            await blacklist.add(
                BlacklistAddInput.model_validate(
                    {
                        "org": target_org,
                        "namespace": namespace,
                        "pattern": b["pattern"],
                        "pattern_type": b["pattern_type"],
                        "scope": scope,
                        "reason": b.get("reason") or "",
                        "created_by": run.actor,
                    }
                ),
                str(pid),
            )


async def _namespace(run: _Run, d: NsDecision, row: dict[str, Any]) -> None:
    """Create the namespace `d` lands on: its landing recorded first, then its row unless
    an earlier run wrote it. Its settings are the source's, less the ones naming the
    source's services; an account keeps its password hash (claimable) unless the source
    revoked it."""
    from server.auth.authz import identity_write
    from server.auth.directory import directory
    from server.auth.grant_claims import account_change
    from server.core import grant_cache
    from server.identity.store import namespaces as namespaces_repo
    from server.observability import audit

    key = source_key(run.bundle, d.source_org, d.source)
    async with account_change(d.target_org, d.target):
        existing = await namespaces_repo.fetch_row(d.target_org, d.target, ch=run.ch)
        landed = await run.ch.query_one(
            "SELECT 1 AS x FROM loom.audit_log WHERE org = {org:String} "
            "AND namespace = {ns:String} AND event_type = {event:String} "
            "AND JSONExtractString(subject, 'source') = {source:String} LIMIT 1",
            params={"org": d.target_org, "ns": d.target, "event": LANDED_EVENT, "source": key},
        )
        if landed is None:
            if existing is not None or await directory().in_use(d.target_org, d.target, ch=run.ch):
                raise SystemExit(f"{d.target_org}/{d.target} is in use on the target: plan again")
            await audit.emit_strict(
                event_type=LANDED_EVENT,
                org=d.target_org,
                namespace=d.target,
                actor=run.actor,
                subject={"source": key, "bundle": run.bundle.digest, "plan": run.plan.digest},
            )
        if existing is not None:
            return
        owner = (
            d.target if d.account else (run.subject(d.source_org, row["owner_email"]) or run.actor)
        )
        new = {**row, **_CLEARED, "org": d.target_org, "namespace": d.target}
        new.update({c: "" for c in _CLEARED_STR}, owner_email=owner, updated_at=run.now)
        if not d.account:
            # Only an account's email names its owner; a hash on anything else signs nobody in.
            new.update(password_hash="", contact_email="")
        elif d.source in run.revoked:
            new["password_hash"] = ""  # revoked on the source: nobody claims it
        with identity_write():
            await run.ch.insert("loom.namespaces", await _typed(run.ch, "namespaces", [new]))
    await grant_cache.changed(d.target_org)
    run.count(d, "namespace")


async def _types_and_groups(run: _Run, decisions: list[NsDecision]) -> None:
    by_target = {(d.source_org, d.source): d for d in decisions}
    have = await run.ch.query_all(
        "SELECT org, namespace, memory_type FROM loom.namespace_types FINAL "
        "WHERE org IN {orgs:Array(String)}",
        params={"orgs": sorted(set(run.plan.orgs.values()))},
    )
    present = {(r["org"], r["namespace"], r["memory_type"]) for r in have}
    types = []
    for t in run.bundle.records("types"):
        d = by_target.get((t["org"], t["namespace"]))
        if d is None or (d.target_org, d.target, t["memory_type"]) in present:
            continue
        types.append({**t, "org": d.target_org, "namespace": d.target, "updated_at": run.now})
    if types:
        await run.ch.insert(
            "loom.namespace_types",
            await _typed(run.ch, "namespace_types", types),
            settings={"async_insert": 0, "wait_for_async_insert": 1},
        )
    groups = []
    for g in run.bundle.records("groups"):
        target_org = run.plan.orgs.get(str(g["org"]))
        if target_org is None or g["group_id"] in run.targets[target_org].groups:
            continue  # the plan refused every grant to a group the target already has
        members = sorted({m for s in g["members"] if (m := run.subject(g["org"], s))})
        groups.append({**g, "org": target_org, "members": members, "version": run.next_version()})
    if groups:
        with _identity():
            await run.ch.insert(
                "loom.principal_groups", await _typed(run.ch, "principal_groups", groups)
            )


def _identity() -> Any:
    from server.auth.authz import identity_write

    return identity_write()


async def _grants(run: _Run, decisions: list[NsDecision], sso_same_issuer: bool) -> None:
    """Each live source grant under its mapped subject, by the import: on a created
    namespace, and on a merged one when the map carries its grants and the subject holds
    no equal or higher role there. A dropped subject's grant is not written."""
    from server.identity.store import grants as grants_repo
    from server.operations.base import grant_rank

    by_source = {(d.source_org, d.source): d for d in decisions}
    held = await run.ch.query_all(
        "SELECT org, namespace, subject, role FROM loom.namespace_grants FINAL "
        "WHERE org IN {orgs:Array(String)} AND revoked_at IS NULL AND status = 'active'",
        params={"orgs": sorted(set(run.plan.orgs.values()))},
    )
    have = {(r["org"], r["namespace"], r["subject"]): str(r["role"]) for r in held}
    rows = []
    for g in run.bundle.records("grants"):
        d = by_source.get((g["org"], g["namespace"]))
        subject = run.subject(g["org"], g["subject"])
        if d is None or subject is None or (d.action == "merge" and not d.grants):
            continue
        prior = have.get((d.target_org, d.target, subject))
        if prior is not None and grant_rank(prior) >= grant_rank(g["role"]):
            continue
        rows.append(
            {
                "org": d.target_org,
                "namespace": d.target,
                "subject": subject,
                "role": g["role"],
                "granted_at": run.now,
                "granted_by": run.actor,
                "revoked_at": None,
                "version": run.next_version(),
                "status": "active",
            }
        )
        run.count(d, "grants")
    with _identity():
        await grants_repo.insert_rows(rows, ch=run.ch)
    if not sso_same_issuer:
        return
    links = []
    for link in run.bundle.records("sso_links"):
        d = by_source.get((link["org"], link["namespace"]))
        if d is None or not d.account or d.source in run.revoked:
            continue
        links.append(
            {
                **link,
                "org": d.target_org,
                "namespace": d.target,
                "linked_by": run.actor,
                "version": run.next_version(),
            }
        )
    if links:
        with _identity():
            await run.ch.insert("loom.sso_links", await _typed(run.ch, "sso_links", links))


async def _seen_ids(ch: Any, org: str, namespace: str) -> set[str]:
    """Every memory id the namespace has held, deleted ones too: a rerun never writes
    back a row the target's owners deleted since the first run."""
    return {
        str(r["id"])
        async for r in stream_rows(
            ch,
            "SELECT DISTINCT toString(memory_id) AS id FROM loom.memory "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            {"org": org, "ns": namespace},
        )
    }


async def _memories(run: _Run, decisions: list[NsDecision]) -> None:
    by_source = {(d.source_org, d.source): d for d in decisions}
    batch: dict[tuple[str, str], list[dict[str, Any]]] = {}
    seen: dict[tuple[str, str], set[str]] = {}
    for m in run.bundle.records("memories"):
        d = by_source.get((m["org"], m["namespace"]))
        if d is None:
            continue
        if d.action == "create":
            if (d.source_org, d.source) not in seen:
                seen[(d.source_org, d.source)] = await _seen_ids(run.ch, d.target_org, d.target)
            if m["memory_id"] in seen[(d.source_org, d.source)]:
                run.count(d, "memories_present")
                continue
        for col in ("user_id", "verified_by", "locked_by"):
            if m.get(col) and m[col] != "-":
                m[col] = run.subject(d.source_org, m[col]) or ("-" if col == "user_id" else "")
        rows = batch.setdefault((d.source_org, d.source), [])
        rows.append(m)
        if len(rows) >= _BATCH:
            await _write_memories(run, d, rows)
            rows.clear()
    for key, rows in batch.items():
        if rows:
            await _write_memories(run, by_source[key], rows)


async def _write_memories(run: _Run, d: NsDecision, raw: list[dict[str, Any]]) -> None:
    from server.identity.api.models import _SnapshotMemoryRow
    from server.memory.app import blacklist_guard
    from server.memory.app import snapshot_rows as snap

    memories = [
        _SnapshotMemoryRow.model_validate(
            {k: v for k, v in m.items() if k not in ("org", "namespace")}
        )
        for m in raw
    ]
    kept = []
    for m in memories:
        if await blacklist_guard.find_match(org=d.target_org, namespace=d.target, value=m.value):
            run.count(d, "memories_refused")
        else:
            kept.append(m)
    if d.action == "merge":
        await _merge_memories(run, d, kept)
        return
    kept, erased = await snap.without_erased(d.target_org, d.target, kept)
    run.count(d, "memories_erased", erased)
    rows = snap.checked_rows(
        snap.restore_rows(
            kept,
            org=d.target_org,
            target_namespace=d.target,
            rebind_agent=None,
            version_base=run.next_version(),
            actor=run.actor,
        )
    )
    run.version += len(rows)
    if rows:
        await snap.insert_version_rows(rows, ch=run.ch)
    run.count(d, "memories", len(rows))


async def _merge_memories(run: _Run, d: NsDecision, memories: list[Any]) -> None:
    """Into a namespace the target already serves: through `memory.bulk_set`, so conflict
    surfacing, pinned peers and the skip of an unchanged restatement hold. The row's time
    of writing is the import's; its stated validity is the source's."""
    from server.memory.api.models_bulk import MAX_BULK_ENTRIES, MemoryBulkSetInput
    from server.memory.app.bulk_set import handle_memory_bulk_set

    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for m in memories:
        groups.setdefault((m.agent, m.user_id, m.session_id), []).append(
            {
                "memory_key": m.memory_key,
                "memory_type": m.memory_type,
                "value": json.loads(m.value),
                "confidence": m.confidence,
                "source_trace": m.source_trace,
                "source_class": "imported",
                "tags": m.tags,
                "entities": m.entities,
                "valid_at": m.valid_at or m.created_at,
                "valid_to": m.valid_to,
                "pinned": m.pinned,
                "char_limit": m.char_limit,
                "files": m.files,
                "concepts": m.concepts,
            }
        )
    for (agent, user_id, session_id), entries in groups.items():
        for start in range(0, len(entries), MAX_BULK_ENTRIES):
            out = await handle_memory_bulk_set(
                MemoryBulkSetInput.model_validate(
                    {
                        "org": d.target_org,
                        "namespace": d.target,
                        "agent": agent,
                        "user_id": user_id,
                        "session_id": session_id,
                        "entries": entries[start : start + MAX_BULK_ENTRIES],
                    }
                )
            )
            run.count(d, "memories", sum(1 for w in out.written if w.version))


async def _live_uris(ch: Any, org: str, namespace: str) -> set[str]:
    return {
        str(r["source_uri"])
        async for r in stream_rows(
            ch,
            "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND superseded_at IS NULL",
            {"org": org, "ns": namespace},
        )
    }


async def _documents(run: _Run, decisions: list[NsDecision]) -> None:
    """Each document through `knowledge.upsert`, with its original: chunked and embedded
    by the target's embedder. A source_uri the target namespace already serves is left as
    it is, whether an earlier run wrote it or the target's owners did."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    by_source = {(d.source_org, d.source): d for d in decisions}
    live: dict[tuple[str, str], set[str]] = {}
    for doc in run.bundle.records("documents"):
        d = by_source.get((doc["org"], doc["namespace"]))
        if d is None:
            continue
        if (d.target_org, d.target) not in live:
            live[(d.target_org, d.target)] = await _live_uris(run.ch, d.target_org, d.target)
        if doc["source_uri"] in live[(d.target_org, d.target)]:
            run.count(d, "documents_present")
            continue
        original = None
        if doc.get("blob_path") and not doc.get("blob_erased_at"):
            original = base64.b64encode(run.bundle.original(doc["blob_path"])).decode()
        await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=d.target_org,
                namespace=d.target,
                source_uri=doc["source_uri"],
                content=doc["content"],
                title=doc.get("title") or "",
                description=doc.get("description") or "",
                tags=doc.get("tags") or [],
                metadata=json.loads(doc.get("metadata") or "{}"),
                original_bytes_b64=original,
                original_filename=doc.get("original_filename") or "",
                blob_content_type=doc.get("blob_content_type") or "",
                agent="" if doc.get("agent") in (None, "-") else doc["agent"],
                session_id="" if doc.get("session_id") in (None, "-") else doc["session_id"],
                source_class="imported",
            )
        )
        run.count(d, "documents")


async def _merge_landings(run: _Run, decisions: list[NsDecision]) -> None:
    """A merge's audit row, once per source namespace and target."""
    from server.observability import audit

    for d in decisions:
        key = source_key(run.bundle, d.source_org, d.source)
        if d.action == "merge" and (d.target, key) not in run.targets[d.target_org].landed:
            await audit.emit_strict(
                event_type=LANDED_EVENT,
                org=d.target_org,
                namespace=d.target,
                actor=run.actor,
                subject={"source": key, "bundle": run.bundle.digest, "plan": run.plan.digest},
            )


async def apply(
    ch: Any, bundle: Bundle, p: Plan, rules: MapFile, targets: Mapping[str, TargetOrg]
) -> dict[str, Any]:
    """Write the plan; return the receipt."""
    run = _Run(ch, bundle, p, targets)
    rows = {(str(r["org"]), str(r["namespace"])): r for r in bundle.records("namespaces")}
    live = [d for d in p.namespaces if d.action != "skip"]
    await _blacklist(run)
    for d in live:
        if d.action == "create":
            await _namespace(run, d, rows[(d.source_org, d.source)])
    await _merge_landings(run, live)
    await _types_and_groups(run, live)
    await _grants(run, live, rules.sso_same_issuer)
    await _memories(run, live)
    await _documents(run, live)
    return {
        "bundle": bundle.digest,
        "plan": p.digest,
        "counts": run.counts,
        "set_up_again": {
            s: [r for r in bundle.records(s) if r["org"] in p.orgs]
            for s in ("service_accounts", "bots", "connected_accounts")
        },
        "left_behind": bundle.manifest.get("left_behind", {}),
    }
