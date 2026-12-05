"""`loom instance export`: one deployment's orgs as a consolidation bundle.

The export runs where the source deployment's servers run, with their settings, and only
reads. Each section is the rows of one kind for the selected orgs. Embeddings, the code
index, caches, traces and rollups are left out: the target builds them again, and the
manifest lists the repositories and sources whose owners register them again.

What is never exported: tokens (none are stored), signing keys, the connected accounts'
encrypted credentials, provider settings, runtime overrides. Password hashes of accounts
are exported (argon2id, no deployment secret mixed in), so the bundle is as sensitive as
the accounts table: it is written with owner-only permissions.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from server.cli.instance_bundle import BundleWriter
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, source_tag

# SCIM's revocation key prefix (`server.auth.revocation.SCIM_PREFIX`) as a SQL literal.
_SCIM = "\\0scim:"
# The subjects among {lowered} revoked outright, by an operator or by SCIM and under any
# case (grants fold case).
REVOKED = (
    f"SELECT lower(replaceOne(jti, '{_SCIM}', '')) AS subject, reason "
    "FROM loom.revoked_tokens FINAL "
    f"WHERE lower(replaceOne(jti, '{_SCIM}', '')) IN {{lowered:Array(String)}} "
    "AND issued_before IS NULL AND expires_at > now()"
)
PG_PAGE = 5000  # Postgres heads per read, export and import alike
# A knowledge source's copy that a source registered there writes again, or one removed
# with its copies retires: it keeps only its own copies, those its `source:<name>` tag marks
# (`source_sync.ours`), with `{sources}` from `_source_tags`. A recording source lists its
# last weeks only and its transcripts are settled when written, so its copies move, as do
# those of a source removed with its copies kept, which no source writes again.
_RESYNCED = (
    "actor = {sync:String} AND JSONExtractString(metadata, 'source_kind') != 'recording' "
    "AND arrayExists(t -> has({sources:Array(String)}, concat(org, '/', namespace, '/', t)), tags)"
)
_STREAM_SETTINGS = {
    "max_execution_time": 0,
    # UTC with its zone: a plain DateTime would read in the source server's time zone.
    "date_time_output_format": "iso",
    "output_format_json_quote_64bit_integers": 0,
    "output_format_json_named_tuples_as_objects": 0,
}


async def stream_rows(
    ch: Any, sql: str, params: dict[str, Any], *, settings: dict[str, Any] | None = None
) -> AsyncIterator[dict[str, Any]]:
    """A SELECT's rows one at a time off one streamed JSONEachRow response: a table of
    millions of rows is read once, never paged and never held."""
    buf = bytearray()
    async with ch.raw_stream(
        f"{sql}\nFORMAT JSONEachRow", params, settings={**_STREAM_SETTINGS, **(settings or {})}
    ) as stream:
        async for chunk in stream:
            buf += chunk
            start = 0
            while (end := buf.find(b"\n", start)) >= 0:
                if end > start:
                    yield json.loads(buf[start:end])
                start = end + 1
            del buf[:start]
    if buf.strip():
        yield json.loads(buf)


async def _deployment_id(ch: Any) -> str:
    row = await ch.query_one("SELECT deployment_id FROM loom.storage_authority FINAL LIMIT 1")
    if not row or not row.get("deployment_id"):
        raise SystemExit("this ClickHouse records no deployment id: start a server on it once")
    return str(row["deployment_id"])


async def refuse_unfinished_erasures(ch: Any, orgs: Sequence[str]) -> None:
    """An export reads rows an unfinished erasure may still delete, and the target would
    keep them: finish or settle every erasure of the selected orgs first."""
    rows = await ch.query_all(
        """
        SELECT toString(id) AS id, org, scope_type, toString(status) AS state
        FROM loom.erasure_requests FINAL
        WHERE org IN {orgs:Array(String)} AND status != 'completed'
        """,
        params={"orgs": list(orgs)},
    )
    if rows:
        listed = ", ".join(f"{r['id']} ({r['org']} {r['scope_type']}, {r['state']})" for r in rows)
        raise SystemExit(
            f"erasures that have not completed reach the selected orgs: {listed}. "
            "Export once each completes (loom doctor lists failed ones)."
        )


async def refuse_unpublished_documents(selected: dict[str, list[str]]) -> None:
    """Under the Postgres authority the documents are read from their ClickHouse
    projection: a commit whose publication is owed would be missed, or a deleted head
    moved. Export once every selected namespace's deliveries settle."""
    from server.core import pg
    from server.knowledge.store import pg_documents

    if not pg.enabled():
        return
    owed = []
    for org, names in selected.items():
        for ns in names:
            pending, parked = await pg_documents.unpublished(org, ns)
            if pending or parked:
                owed.append(f"{org}/{ns} ({pending} owed, {parked} parked)")
    if owed:
        raise SystemExit(
            "document publications have not finished: " + ", ".join(owed) + ". Stop writes "
            "and export once they settle (parked ones need the delivery worker's repair)."
        )


def exported_namespace(row: dict[str, Any]) -> bool:
    """A memory namespace the organization holds: not a code index's or a benchmark's,
    not a mirror's or a code store's (the index rebuilds them), not a collection (which does
    not move), and not soft-deleted."""
    from server.auth.sharing import is_collection
    from server.core.naming import is_reserved_name

    name = str(row["namespace"])
    return (
        row.get("kind", "memory") == "memory"
        and bool(row.get("active", True))
        and not (is_reserved_name(name) or is_collection(name))
    )


def select_namespaces(
    rows: list[dict[str, Any]],
    grants: list[dict[str, Any]],
    wanted: list[str] | None,
    links: Iterable[dict[str, Any]] = (),
) -> dict[str, list[str]]:
    """Per org, the namespaces the bundle carries: every exported namespace, or the
    `wanted` ones together with the accounts that own them or hold grants on them, by
    handle or by an email of theirs (contact or single sign-on `links`), so the plan can
    place every subject they name: single sign-on on the source admits no one by an
    address a revoked or password account names."""
    from server.cli.instance_plan import is_account

    out: dict[str, set[str]] = {}
    for r in rows:
        if exported_namespace(r) and (wanted is None or r["namespace"] in wanted):
            out.setdefault(str(r["org"]), set()).add(str(r["namespace"]))
    if wanted is not None:
        named: dict[str, set[str]] = {}
        for r in rows:
            if r["namespace"] in out.get(str(r["org"]), set()):
                named.setdefault(str(r["org"]), set()).add(str(r.get("owner_email") or "").lower())
        for g in grants:
            if g["namespace"] in out.get(str(g["org"]), set()):
                named.setdefault(str(g["org"]), set()).add(str(g["subject"]).lower())
        linked: dict[tuple[str, str], set[str]] = {}
        for link in links:
            key = (str(link["org"]), str(link["namespace"]))
            linked.setdefault(key, set()).add(str(link["email"]).lower())
        for r in rows:
            org, name = str(r["org"]), str(r["namespace"])
            email = str(r.get("contact_email") or "")
            spelled = {name.lower(), email.lower(), *linked.get((org, name), ())}
            if is_account(r) and exported_namespace(r) and (spelled - {""}) & named.get(org, set()):
                out.setdefault(org, set()).add(name)
    return {org: sorted(names) for org, names in out.items()}


def _write(w: BundleWriter, section: str, rows: Iterable[dict[str, Any]]) -> None:
    with w.section(section) as sink:
        for r in rows:
            sink.write(r)


async def _table(w: BundleWriter, ch: Any, section: str, sql: str, params: dict[str, Any]) -> None:
    with w.section(section) as sink:
        async for r in stream_rows(ch, sql, params):
            sink.write(r)


def _pairs(selected: dict[str, list[str]]) -> list[tuple[str, str]]:
    return [(org, ns) for org, names in selected.items() for ns in names]


async def _identity_sections(
    w: BundleWriter,
    ch: Any,
    orgs: list[str],
    selected: dict[str, list[str]],
) -> None:
    p: dict[str, Any] = {"orgs": orgs, "pairs": _pairs(selected)}
    in_orgs = "org IN {orgs:Array(String)}"
    in_ns = "(org, namespace) IN {pairs:Array(Tuple(String, String))}"
    await _table(
        w, ch, "namespace_types", f"SELECT * FROM loom.namespace_types FINAL WHERE {in_ns}", p
    )
    # A policy only restricts: carried as written, it never widens what a caller may do.
    await _table(
        w,
        ch,
        "namespace_policies",
        f"SELECT * FROM loom.namespace_policies FINAL WHERE {in_ns} AND tombstoned_at IS NULL",
        p,
    )
    await _table(w, ch, "namespace_guides", f"SELECT * FROM loom.namespace_guides WHERE {in_ns}", p)
    await _table(
        w, ch, "sso_links", f"SELECT * FROM loom.sso_links FINAL WHERE {in_ns} AND linked = 1", p
    )
    # Listed for their owners to set up again: credentials the source issued or encrypted,
    # and trust it placed in an outside issuer, never move.
    await _table(
        w,
        ch,
        "service_accounts",
        "SELECT org, name, sa_subject, kind, created_by, namespaces, roles "
        f"FROM loom.service_accounts FINAL WHERE {in_orgs} AND revoked_at IS NULL "
        "AND (expires_at IS NULL OR expires_at > now())",
        p,
    )
    await _table(
        w,
        ch,
        "bots",
        "SELECT org, name, issuer, ns_roles, updated_by FROM loom.machine_identities FINAL "
        f"WHERE {in_orgs} AND active",
        p,
    )
    await _table(
        w,
        ch,
        "connected_accounts",
        f"SELECT org, subject, kind FROM loom.connected_accounts FINAL WHERE {in_orgs} AND active",
        p,
    )
    # The namespaces' refusals, the org's, and the deployment-wide ones ('*'), which the
    # importer narrows to the namespaces it lands: a source's wider refusal is not the
    # target's to impose on namespaces it did not bring.
    await _table(
        w,
        ch,
        "blacklist",
        f"""
        SELECT * FROM loom.blacklist FINAL
        WHERE ({in_ns} OR (org IN {{orgs:Array(String)}} AND namespace = '*') OR org = '*')
          AND tombstoned_at IS NULL
        """,
        p,
    )


def _revocation_keys(
    rows: Iterable[Any], grants: Iterable[Any], users: Iterable[tuple[str, str]]
) -> list[str]:
    """The keys the source may have revoked a subject the bundle brings under, lower-cased
    as `REVOKED` compares them: each namespace's name (an account's) and owner, each grant's
    subject, and each end user's `<org>/user:<id>` (`end_user_revocation_subject`)."""
    from server.core.principals import USER, end_user_revocation_subject

    keys = {str(r["namespace"]) for r in rows} | {str(g["subject"]) for g in grants}
    keys |= {str(r["owner_email"]) for r in rows if r.get("owner_email")}
    keys |= {end_user_revocation_subject(org, f"{USER}{user}") for org, user in users}
    return sorted({k.lower() for k in keys})


Counts = dict[str, dict[str, dict[str, int]]]  # org → namespace → section → rows


def _count(counts: Counts, org: str, ns: str, section: str) -> None:
    per = counts.setdefault(org, {}).setdefault(ns, {})
    per[section] = per.get(section, 0) + 1


async def _memories(
    w: BundleWriter, ch: Any, selected: dict[str, list[str]], counts: Counts
) -> set[tuple[str, str]]:
    """Every live head of each namespace, as the snapshot payload's rows plus their org
    and namespace; returns each (org, user id) of an end user they name."""
    from server.core.naming import is_anonymous_user
    from server.identity.api.models import _SnapshotMemoryRow
    from server.memory.app import snapshot_rows as snap

    keep = _SnapshotMemoryRow.model_fields
    users: set[tuple[str, str]] = set()
    with w.section("memories") as sink:
        for org, names in selected.items():
            for ns in names:
                async for r in memory_heads(ch, org, ns):
                    sink.write({"org": org, "namespace": ns, **snap.snapshot_fields(r, keep)})
                    _count(counts, org, ns, "memories")
                    if not is_anonymous_user(user := str(r.get("user_id") or "")):
                        users.add((org, user))
    return users


async def memory_heads(ch: Any, org: str, ns: str) -> AsyncIterator[dict[str, Any]]:
    """A namespace's live heads: from the authority under Postgres (ClickHouse may lag a
    committed delete), one streamed read of ClickHouse otherwise."""
    from server.core import pg
    from server.memory.app.snapshot_rows import SNAPSHOT_SELECT
    from server.memory.store import pg_memory
    from server.memory.store.rows import identity_key

    if pg.enabled():
        after = None
        while True:
            page = await pg_memory.live_heads_in(org, ns, after=after, limit=PG_PAGE)
            for r in page:
                yield r
            if len(page) < PG_PAGE:
                return
            after = identity_key(page[-1])
    async for r in stream_rows(
        ch,
        f"SELECT toString(memory_id) AS memory_id, {SNAPSHOT_SELECT} FROM loom.memory FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL",
        {"org": org, "ns": ns},
    ):
        yield r


async def _source_tags(ch: Any, orgs: list[str]) -> list[str]:
    """`<org>/<namespace>/source:<name>` of each knowledge source of `orgs` that writes its
    copies again or retires them: one registered, or one removed with its copies to retire
    (`_RESYNCED`)."""
    rows = await ch.query_all(
        "SELECT org, namespace, name FROM loom.knowledge_sources FINAL "
        "WHERE org IN {orgs:Array(String)} AND (active OR pending_delete)",
        params={"orgs": orgs},
    )
    return [f"{r['org']}/{r['namespace']}/{source_tag(str(r['name']))}" for r in rows]


async def _documents(
    w: BundleWriter, ch: Any, selected: dict[str, list[str]], counts: Counts, sources: list[str]
) -> None:
    """Each namespace's live documents and the originals they serve. An original the
    source cannot read back fails the export: a bundle that silently drops it would leave
    the target serving 410 for a document the source still serves."""
    from server.knowledge.store import blobs

    originals: list[tuple[str, str, str, str]] = []
    with w.section("documents") as sink:
        for org, names in selected.items():
            for ns in names:
                # An end user's document stays behind: the writer takes its user from the
                # caller's token only, so the target could not erase it as theirs. So does
                # a synced copy while a source of its namespace writes it again or retires it
                # (`_RESYNCED`).
                async for d in stream_rows(
                    ch,
                    "SELECT * FROM loom.documents FINAL WHERE org = {org:String} "
                    "AND namespace = {ns:String} AND superseded_at IS NULL AND user_id = '-' "
                    f"AND NOT ({_RESYNCED})",
                    {"org": org, "ns": ns, "sync": SYNC_WORKER_ACTOR, "sources": sources},
                ):
                    if d.get("blob_path") and not d.get("blob_erased_at"):
                        originals.append((org, ns, str(d["blob_path"]), str(d["source_uri"])))
                    sink.write(d)
                    _count(counts, org, ns, "documents")
    # Read after each stream is closed: a slow object read never stalls an open response.
    for org, ns, sha, uri in originals:
        stored = await blobs.locate(org, ns, sha, ch=ch)
        data = await blobs.read(org, ns, sha, stored=stored, ch=ch) if stored else None
        if data is None or w.original(data) != sha:
            raise SystemExit(
                f"{org}/{ns} document {uri!r}: its original {sha} cannot be read back as "
                "stored; repair it or erase the document"
            )


async def _left_behind(
    ch: Any, orgs: list[str], only: dict[str, list[str]] | None, sources: list[str]
) -> dict[str, Any]:
    """What the target rebuilds or its owners redo, named in the manifest for the plan: of
    the whole orgs, or with `--namespace` of the exported namespaces (org → names) only."""
    keys = [f"{o}/{n}" for o, names in (only or {}).items() for n in names]
    p = {"orgs": orgs, "keys": keys, "sync": SYNC_WORKER_ACTOR, "sources": sources}
    scope = "org IN {orgs:Array(String)}" + (
        " AND concat(org, '/', namespace) IN {keys:Array(String)}" if only is not None else ""
    )
    repos = await ch.query_all(
        f"SELECT org, namespace, repo, git_remote FROM loom.code_repos FINAL WHERE {scope} "
        "AND active",
        params=p,
    )
    to_register = await ch.query_all(
        "SELECT org, namespace, name, kind FROM loom.knowledge_sources FINAL "
        f"WHERE {scope} AND active AND NOT pending_delete",
        params=p,
    )
    rows = await ch.query_all(
        "SELECT 'conversations' AS kind, org, count() AS n FROM loom.conversations "
        f"WHERE {scope} AND tombstoned_at IS NULL GROUP BY org "
        "UNION ALL SELECT 'session_briefs', org, count() FROM loom.session_briefs FINAL "
        f"WHERE {scope} AND tombstoned_at IS NULL GROUP BY org "
        "UNION ALL SELECT 'tasks', org, count() FROM loom.tasks FINAL "
        f"WHERE {scope} AND is_deleted = 0 GROUP BY org "
        "UNION ALL SELECT 'shared', org, count() FROM loom.shared FINAL "
        f"WHERE {scope} AND tombstoned_at IS NULL GROUP BY org "
        "UNION ALL SELECT 'memory_records', org, count() FROM loom.memory_records FINAL "
        f"WHERE {scope} AND tombstoned_at IS NULL GROUP BY org "
        "UNION ALL SELECT 'documents_of_end_users', org, count() FROM loom.documents FINAL "
        f"WHERE {scope} AND superseded_at IS NULL AND user_id != '-' GROUP BY org "
        "UNION ALL SELECT 'documents_of_sources', org, count() FROM loom.documents FINAL "
        f"WHERE {scope} AND superseded_at IS NULL AND user_id = '-' AND {_RESYNCED} GROUP BY org",
        params=p,
    )
    return {"code_repos": repos, "knowledge_sources": to_register, "rows": rows}


async def export(
    ch: Any, *, orgs: list[str], namespaces: list[str] | None, out: Path
) -> dict[str, Any]:
    """Write the bundle; return its manifest."""
    from server.core import pg

    await refuse_unfinished_erasures(ch, orgs)
    source = await _deployment_id(ch)
    p = {"orgs": orgs}
    in_orgs = "WHERE org IN {orgs:Array(String)}"
    rows = [r async for r in stream_rows(ch, f"SELECT * FROM loom.namespaces FINAL {in_orgs}", p)]
    grants = [
        r
        async for r in stream_rows(
            ch,
            f"SELECT * FROM loom.namespace_grants FINAL {in_orgs} "
            "AND revoked_at IS NULL AND status = 'active'",
            p,
        )
    ]
    links = await ch.query_all(
        f"SELECT email, org, namespace FROM loom.sso_links FINAL {in_orgs} AND linked = 1",
        params=p,
    )
    selected = select_namespaces(rows, grants, namespaces, links)
    # An account pulled in for the grants it holds brings its row, not its content.
    content = {
        org: [n for n in names if namespaces is None or n in namespaces]
        for org, names in selected.items()
    }
    found = {n for names in content.values() for n in names}
    missing = sorted(set(orgs) - set(content)) + sorted(set(namespaces or ()) - found)
    if missing:
        raise SystemExit(f"no memory namespace to export: {', '.join(missing)}")
    await refuse_unpublished_documents(content)
    w = BundleWriter(out)
    rows = [r for r in rows if r["namespace"] in selected.get(r["org"], ())]
    grants = [g for g in grants if g["namespace"] in content.get(g["org"], ())]
    _write(w, "namespaces", rows)
    _write(w, "grants", grants)
    await _identity_sections(w, ch, orgs, selected)
    counts: Counts = {}
    sources = await _source_tags(ch, orgs)
    users = await _memories(w, ch, content, counts)
    await _documents(w, ch, content, counts, sources)
    # No grant of a subject the source revoked lands, and an account it revoked lands with
    # no password (`instance_import._grants`, `_land`).
    keys = _revocation_keys(rows, grants, users)
    await _table(w, ch, "revoked", REVOKED, {"lowered": keys})
    return w.finish(
        {
            "source": {
                "deployment_id": source,
                "authority": "postgres" if pg.enabled() else "clickhouse",
            },
            "exported_at": datetime.now(UTC).isoformat(),
            "orgs": orgs,
            "namespaces": selected,
            "content": content,  # the namespaces whose content moves; the rest are rows only
            "counts": counts,
            "left_behind": await _left_behind(
                ch, orgs, None if namespaces is None else content, sources
            ),
        }
    )
