"""`loom instance import`: a consolidation bundle into this deployment, by a reviewed plan.

The plan (`instance_plan`) is computed against the target as it is now and refused while it
has problems; `--apply` takes the digest the dry run printed and refuses a plan that has
changed since, or a different bundle. Each namespace the plan lands is one landing: an
`instance.import` audit row naming its source before its first row, and an
`instance.import.done` row once its grants, memories and documents are written. A rerun
skips a finished landing whole, so nothing the target's owners changed since comes back;
an unfinished one resumes, writing no memory id or document the namespace has held and no
grant its subject already holds or a target admin revoked.

A created namespace receives its memories as a restore does (every column,
`source_class=imported`, the importing command as `actor`); a merged one through
`memory.bulk_set`, with its admission. Documents go through `knowledge.upsert` with their
originals, so the target's embedder embeds them; memories are embedded by the embedding
worker's next full pass. Every model call is made for the target org.
"""

from __future__ import annotations

import base64
import json
import time
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from server.cli.instance_bundle import Bundle
from server.cli.instance_export import stream_rows
from server.cli.instance_plan import MapFile, NsDecision, Plan, TargetOrg, is_account, plan

LANDED = "instance.import"
DONE = "instance.import.done"
_BATCH = 500
# Settings that name the source's own services or rows: cleared, the target's owners set
# them again.
_CLEARED: dict[str, Any] = {
    "rerank_endpoint": "",
    "classify_endpoint": "",
    "released_aliases": [],
    "budget_alert_inbox": "",
}
# A row in any other state is history, not a fact a merge states again.
_MERGED_STATUS = "active"
_SEQUENTIAL = " SETTINGS select_sequential_consistency = 1"


def source_key(bundle: Bundle, org: str, name: str) -> str:
    return f"{bundle.manifest['source']['deployment_id']}/{org}/{name}"


async def load_target(
    ch: Any, target_orgs: Iterable[str]
) -> tuple[dict[str, TargetOrg], dict[str, list[str]]]:
    """Each target org's state the plan reads, and every account on the deployment by
    lower-cased email (contact or linked single sign-on)."""
    orgs = sorted(set(target_orgs))
    p = {"orgs": orgs, "events": [LANDED, DONE]}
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
    landings = await ch.query_all(
        "SELECT DISTINCT event_type, org, JSONExtractString(subject, 'name') AS name, "
        "JSONExtractString(subject, 'source') AS source FROM loom.audit_log "
        "WHERE org IN {orgs:Array(String)} AND event_type IN {events:Array(String)}" + _SEQUENTIAL,
        params=p,
    )
    out: dict[str, TargetOrg] = {}
    for org in orgs:
        mine = [r for r in rows if r["org"] == org]
        names: dict[str, Mapping[str, Any]] = {str(r["namespace"]): r for r in mine}
        for r in mine:  # a released alias still redirects to its account
            for alias in r.get("released_aliases") or []:
                names.setdefault(str(alias), {"kind": "alias", "active": False})

        def pairs(event: str, org: str = org) -> frozenset[tuple[str, str]]:
            return frozenset(
                (str(r["name"]), str(r["source"]))
                for r in landings
                if r["org"] == org and r["event_type"] == event
            )

        out[org] = TargetOrg(
            namespaces=names,
            subjects=frozenset(
                {str(r["namespace"]) for r in mine if is_account(r)}
                | {str(g["subject"]) for g in grants if g["org"] == org}
                | {str(r["owner_email"]) for r in mine if r.get("owner_email")}
            ),
            groups=frozenset(str(g["group_id"]) for g in groups if g["org"] == org),
            landed=pairs(LANDED),
            done=pairs(DONE),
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
    subjects: dict[str, set[str]] = {}

    def add(org: Any, subject: Any) -> None:
        subjects.setdefault(str(org), set()).add(str(subject))

    for g in bundle.records("grants"):
        add(g["org"], g["subject"])
    for r in rows:
        if not is_account(r) and r.get("owner_email"):
            add(r["org"], r["owner_email"])
    groups: dict[str, set[str]] = {}
    for g in bundle.records("groups"):
        groups.setdefault(str(g["org"]), set()).add(str(g["group_id"]))
        for m in g.get("members") or []:
            add(g["org"], m)
    for m in bundle.records("memories"):  # an end user's rows follow their decision
        if m.get("user_id") not in (None, "", "-"):
            add(m["org"], f"user:{m['user_id']}")
    links: dict[str, dict[str, list[str]]] = {}
    for link in bundle.records("sso_links"):
        links.setdefault(str(link["org"]), {}).setdefault(str(link["namespace"]), []).append(
            str(link["email"])
        )
    return plan(
        bundle=bundle.digest,
        source=bundle.manifest["source"]["deployment_id"],
        rules=rules,
        namespace_rows=rows,
        selected=bundle.manifest["namespaces"],
        grant_subjects=subjects,
        groups=groups,
        links=links,
        revoked={str(r["subject"]) for r in bundle.records("revoked")},
        targets=targets,
        signs_in=signs_in,
    )


async def _typed(ch: Any, table: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Bundle rows (JSON values) as the typed insert takes them: the columns this
    deployment's table has, each DateTime read back from its ISO text."""
    cols = await ch.query_all(
        "SELECT name, type FROM system.columns WHERE database = 'loom' AND table = {t:String} "
        "AND default_kind NOT IN ('MATERIALIZED', 'ALIAS')",
        params={"t": table},
    )
    types = {str(r["name"]): str(r["type"]) for r in cols}
    out = []
    for r in rows:
        row = {}
        for c, t in types.items():
            if c in r:
                v = r[c]
                row[c] = datetime.fromisoformat(v) if "DateTime" in t and isinstance(v, str) else v
        out.append(row)
    return out


class _Run:
    """One apply: the plan, the bundle and what was written, for the receipt."""

    def __init__(self, ch: Any, bundle: Bundle, p: Plan, targets: Mapping[str, TargetOrg]) -> None:
        from server.core.datetimes import naive_utc_now_seconds
        from server.memory.app.provenance import writer_actor
        from server.memory.domain.provenance import cli_actor

        self.ch = ch
        self.bundle = bundle
        self.plan = p
        self.targets = targets
        self.actor = writer_actor(fallback=cli_actor("instance"))
        self.subjects = p.subject_map()
        self.version = time.time_ns()
        self.now = naive_utc_now_seconds()
        self.revoked = {str(r["subject"]) for r in bundle.records("revoked")}
        self.counts: dict[str, dict[str, int]] = {}

    def next_version(self) -> int:
        self.version += 1
        return self.version

    def key(self, org: str, name: str) -> str:
        return source_key(self.bundle, org, name)

    def count(self, d: NsDecision, what: str, n: int = 1) -> None:
        per = self.counts.setdefault(f"{d.target_org}/{d.target}", {})
        per[what] = per.get(what, 0) + n

    def subject(self, org: str, s: str) -> str | None:
        """The target subject of source subject `s`; None when dropped."""
        return self.subjects.get((org, s), s)

    def user_id(self, org: str, u: str) -> str | None:
        """A row's user as the plan decided `user:<id>`; None when dropped."""
        if u in ("", "-"):
            return u
        t = self.subject(org, f"user:{u}")
        return None if t is None else t.removeprefix("user:")

    async def audit(self, event: str, org: str, namespace: str, name: str, source: str) -> None:
        from server.observability import audit

        await audit.emit_strict(
            event_type=event,
            org=org,
            namespace=namespace,
            actor=self.actor,
            subject={
                "name": name,
                "source": source,
                "bundle": self.bundle.digest,
                "plan": self.plan.digest,
            },
        )


def _identity() -> Any:
    from server.auth.authz import identity_write

    return identity_write()


def _for(d: NsDecision) -> Any:
    """Model calls (embedding, extraction) made for the target namespace's org."""
    from server.llm import customer

    return customer.for_org(d.target_org, namespace=d.target)


async def _land(run: _Run, d: NsDecision, row: dict[str, Any]) -> None:
    """Record the landing, then, for a created namespace, write its row unless an earlier
    run did. Its settings are the source's, less the ones naming the source's services; an
    account keeps its password hash (claimable) unless the source revoked it."""
    from server.auth.directory import directory
    from server.auth.grant_claims import account_change
    from server.core import grant_cache
    from server.identity.store import namespaces as namespaces_repo

    key = run.key(d.source_org, d.source)
    landed = (d.target, key) in run.targets[d.target_org].landed
    if d.action == "merge":
        if not landed:
            await run.audit(LANDED, d.target_org, d.target, d.target, key)
        return
    async with account_change(d.target_org, d.target):
        existing = await namespaces_repo.fetch_row(d.target_org, d.target, ch=run.ch)
        if not landed:
            if existing is not None or await directory().in_use(d.target_org, d.target, ch=run.ch):
                raise SystemExit(f"{d.target_org}/{d.target} is in use on the target: plan again")
            await run.audit(LANDED, d.target_org, d.target, d.target, key)
        if existing is not None:
            return
        owner = d.target if d.account else (run.subject(d.source_org, row["owner_email"]) or "")
        new = {**row, **_CLEARED, "org": d.target_org, "namespace": d.target}
        new.update(owner_email=owner or run.actor, updated_at=run.now)
        if not d.account:
            # Only an account's email names its owner; a hash on anything else signs nobody in.
            new.update(password_hash="", contact_email="")
        elif d.source in run.revoked:
            new["password_hash"] = ""  # revoked on the source: nobody claims it
        with _identity():
            await run.ch.insert("loom.namespaces", await _typed(run.ch, "namespaces", [new]))
    await grant_cache.changed(d.target_org)
    run.count(d, "namespace")


async def _types(run: _Run, d: NsDecision) -> None:
    """A created namespace's per-type settings: a merged one keeps the target's."""
    rows = [
        {**t, "org": d.target_org, "namespace": d.target, "updated_at": run.now}
        for t in run.bundle.records("types")
        if (t["org"], t["namespace"]) == (d.source_org, d.source)
    ]
    if rows:
        await run.ch.insert(
            "loom.namespace_types",
            await _typed(run.ch, "namespace_types", rows),
            settings={"async_insert": 0, "wait_for_async_insert": 1},
        )


async def _blacklist(run: _Run, d: NsDecision, patterns: list[dict[str, Any]]) -> None:
    """The source's refusals that reach the source namespace (its own, its org's and the
    deployment-wide ones), each narrowed to the namespace it lands on: the target's other
    namespaces are not the source's to refuse for. One id per pattern and landing, so a
    pattern the target's owners removed is not added back."""
    from server.memory.api.models_blacklist import BlacklistAddInput
    from server.memory.app import blacklist

    ids = [
        uuid.uuid5(uuid.UUID(str(b["pattern_id"])), f"{d.target_org}/{d.target}") for b in patterns
    ]
    have = await run.ch.query_all(
        "SELECT DISTINCT toString(pattern_id) AS id FROM loom.blacklist "
        "WHERE pattern_id IN {ids:Array(UUID)}",
        params={"ids": [str(i) for i in ids]},
    )
    present = {str(r["id"]) for r in have}
    for b, pid in zip(patterns, ids, strict=True):
        reaches = b["org"] == "*" or (
            b["org"] == d.source_org and b["namespace"] in ("*", d.source)
        )
        if not reaches or str(pid) in present:
            continue
        await blacklist.add(
            BlacklistAddInput.model_validate(
                {
                    "org": d.target_org,
                    "namespace": d.target,
                    "pattern": b["pattern"],
                    "pattern_type": b["pattern_type"],
                    "scope": "namespace",
                    "reason": b.get("reason") or "",
                    "created_by": run.actor,
                }
            ),
            str(pid),
        )
        run.count(d, "refusals")


async def _groups(run: _Run, decisions: list[NsDecision]) -> None:
    """The groups the plan keeps and the target org does not have (or an earlier run of
    this source created and did not finish), with their mapped members."""
    kept = {(s.source_org, s.subject) for s in run.plan.subjects if s.action == "keep"}
    orgs = {d.source_org for d in decisions}
    rows = []
    for g in run.bundle.records("groups"):
        org, name = str(g["org"]), f"group:{g['group_id']}"
        if org not in orgs or (org, name) not in kept:
            continue
        target_org, key = run.plan.orgs[org], run.key(org, name)
        target = run.targets[target_org]
        if (name, key) not in target.landed:
            await run.audit(LANDED, target_org, "*", name, key)
        elif g["group_id"] in target.groups:
            continue  # landed by an earlier run: its members are the target's now
        members = sorted({m for s in g["members"] if (m := run.subject(org, s))})
        rows.append({**g, "org": target_org, "members": members, "version": run.next_version()})
    if rows:
        with _identity():
            await run.ch.insert(
                "loom.principal_groups", await _typed(run.ch, "principal_groups", rows)
            )


async def _grants(run: _Run, decisions: list[NsDecision], sso_same_issuer: bool) -> None:
    """Each live source grant under its mapped subject, by the import: on a created
    namespace, and on a merged one when the map carries its grants. Never written: a
    dropped subject's, one the subject already holds at that role or higher, one a target
    admin revoked."""
    from server.identity.store import grants as grants_repo
    from server.operations.base import grant_rank

    by_source = {(d.source_org, d.source): d for d in decisions}
    held = await run.ch.query_all(
        "SELECT org, namespace, subject, role, revoked_at IS NOT NULL AS revoked "
        "FROM loom.namespace_grants FINAL WHERE org IN {orgs:Array(String)}" + _SEQUENTIAL,
        params={"orgs": sorted({d.target_org for d in decisions})},
    )
    have = {
        (r["org"], r["namespace"], r["subject"]): "" if r["revoked"] else str(r["role"])
        for r in held
    }
    rows = []
    for g in run.bundle.records("grants"):
        d = by_source.get((g["org"], g["namespace"]))
        subject = run.subject(g["org"], g["subject"])
        if d is None or subject is None or (d.action == "merge" and not d.grants):
            continue
        prior = have.get((d.target_org, d.target, subject))
        if prior == "" or (prior is not None and grant_rank(prior) >= grant_rank(g["role"])):
            continue
        have[(d.target_org, d.target, subject)] = str(g["role"])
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
    links = [
        {
            **link,
            "org": d.target_org,
            "namespace": d.target,
            "linked_by": run.actor,
            "version": run.next_version(),
        }
        for link in run.bundle.records("sso_links")
        if sso_same_issuer
        and (d := by_source.get((link["org"], link["namespace"]))) is not None
        and d.account
        and d.source not in run.revoked
    ]
    if links:
        with _identity():
            await run.ch.insert("loom.sso_links", await _typed(run.ch, "sso_links", links))


async def _seen(ch: Any, column: str, org: str, namespace: str) -> set[str]:
    """Every memory id or document source_uri the namespace has held, deleted ones too."""
    table = "memory" if column == "memory_id" else "documents"
    return {
        str(r["v"])
        async for r in stream_rows(
            ch,
            f"SELECT DISTINCT toString({column}) AS v FROM loom.{table} "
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
        k = (d.source_org, d.source)
        if d.action == "create":
            if k not in seen:
                seen[k] = await _seen(run.ch, "memory_id", d.target_org, d.target)
            if m["memory_id"] in seen[k]:
                run.count(d, "memories_present")
                continue
        user = run.user_id(d.source_org, str(m.get("user_id") or "-"))
        if user is None:
            run.count(d, "memories_of_dropped_users")
            continue
        m["user_id"] = user
        rows = batch.setdefault(k, [])
        rows.append(m)
        if len(rows) >= _BATCH:
            await _write_memories(run, d, rows)
            rows.clear()
    for k, rows in batch.items():
        if rows:
            await _write_memories(run, by_source[k], rows)


async def _write_memories(run: _Run, d: NsDecision, raw: list[dict[str, Any]]) -> None:
    from server.identity.api.models import _SnapshotMemoryRow
    from server.memory.app import blacklist_guard
    from server.memory.app import snapshot_rows as snap

    kept = []
    for m in raw:
        row = _SnapshotMemoryRow.model_validate(
            {k: v for k, v in m.items() if k not in ("org", "namespace")}
        )
        if await blacklist_guard.find_match(org=d.target_org, namespace=d.target, value=row.value):
            run.count(d, "memories_refused")
        else:
            kept.append(row)
    with _for(d):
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


def _bulk_entry(m: Any) -> dict[str, Any] | None:
    """A source head as a `memory.bulk_set` entry, None when it is no live fact: a row in
    another state, or one past its expiry. Its time of writing becomes the import's; its
    validity, sensitivity, expiry and temporal anchor stay the source's."""
    if m.status != _MERGED_STATUS:
        return None
    ttl = None
    if m.expires_at is not None:
        expires = m.expires_at if m.expires_at.tzinfo else m.expires_at.replace(tzinfo=UTC)
        ttl = int((expires - datetime.now(UTC)).total_seconds())
        if ttl <= 0:
            return None
    return {
        "memory_key": m.memory_key,
        "memory_type": m.memory_type,
        "value": json.loads(m.value),
        "confidence": m.confidence,
        "source_trace": m.source_trace,
        "source_class": "imported",
        "ttl_seconds": ttl,
        "tags": m.tags,
        "entities": m.entities,
        "temporal_anchor": m.temporal_anchor.isoformat() if m.temporal_anchor else None,
        "temporal_confidence": m.temporal_confidence,
        "valid_at": m.valid_at or m.created_at,
        "valid_to": m.valid_to,
        "char_limit": m.char_limit,
        "pinned": m.pinned,
        "files": m.files,
        "concepts": m.concepts,
        "evidence": m.evidence,
        "grounding": m.grounding,
        "sensitivity": m.sensitivity,
    }


async def _merge_memories(run: _Run, d: NsDecision, memories: list[Any]) -> None:
    """Into a namespace the target already serves: through `memory.bulk_set`, so conflict
    surfacing, pinned peers and the skip of an unchanged restatement hold."""
    from server.memory.api.models_bulk import MAX_BULK_ENTRIES, MemoryBulkSetInput
    from server.memory.app.bulk_set import handle_memory_bulk_set

    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for m in memories:
        if (entry := _bulk_entry(m)) is None:
            run.count(d, "memories_not_live")
            continue
        groups.setdefault((m.agent, m.user_id, m.session_id), []).append(entry)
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


async def _documents(run: _Run, decisions: list[NsDecision]) -> None:
    """Each document through `knowledge.upsert`, with its original: chunked and embedded
    by the target's embedder. A source_uri the target namespace serves or has served is
    left as it is, whether an earlier run wrote it or the target's owners did."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    by_source = {(d.source_org, d.source): d for d in decisions}
    seen: dict[tuple[str, str], set[str]] = {}
    for doc in run.bundle.records("documents"):
        d = by_source.get((doc["org"], doc["namespace"]))
        if d is None:
            continue
        if (d.target_org, d.target) not in seen:
            seen[(d.target_org, d.target)] = await _seen(
                run.ch, "source_uri", d.target_org, d.target
            )
        if doc["source_uri"] in seen[(d.target_org, d.target)]:
            run.count(d, "documents_present")
            continue
        original = None
        if doc.get("blob_path") and not doc.get("blob_erased_at"):
            original = base64.b64encode(run.bundle.original(doc["blob_path"])).decode()
        with _for(d):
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


async def apply(
    ch: Any, bundle: Bundle, p: Plan, rules: MapFile, targets: Mapping[str, TargetOrg]
) -> dict[str, Any]:
    """Write the plan; return the receipt."""
    run = _Run(ch, bundle, p, targets)
    rows = {(str(r["org"]), str(r["namespace"])): r for r in bundle.records("namespaces")}
    patterns = list(bundle.records("blacklist"))
    todo = []
    for d in p.namespaces:
        if d.action == "skip":
            continue
        if (d.target, run.key(d.source_org, d.source)) in targets[d.target_org].done:
            run.count(d, "already_imported")
            continue
        todo.append(d)
    for d in todo:  # every landing and its refusals before any content
        with _for(d):
            await _land(run, d, rows[(d.source_org, d.source)])
            if d.action == "create":
                await _types(run, d)
            await _blacklist(run, d, patterns)
    await _groups(run, todo)
    await _grants(run, todo, rules.sso_same_issuer)
    await _memories(run, todo)
    await _documents(run, todo)
    for d in todo:
        await run.audit(DONE, d.target_org, d.target, d.target, run.key(d.source_org, d.source))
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
