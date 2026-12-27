"""The gate of a tracker binding on Loom's store: what its caller reads of it, and its reads
through Loom's own ClickHouse client.

A binding reads only its own org's namespaces, intersected with the caller's reach: each
read namespace the caller may view (`authz.row_reach`, which also applies a narrowed
audience), their derived shadows the caller's label scope admits, no document row the
label condition leaves out (`label_scope.namespaces_sql`), no document every read of the
namespaces withholds now (`copy_freshness.withheld`), no link of an extractor version the
links audit serves as a lead (`link_audits.downgrade_for`) and no row stored under the name
of a derived rule a read namespace registers. A grant, directory, label, field class or
relation registry state that cannot be read refuses the read rather than narrowing it in
silence. A read namespace the caller views that declares a field class the request does not
read refuses the read too, as the rows are masked nowhere; a scope asked for counts is built
for such a request, as its statements select no value. A withhold state that cannot be read
does not refuse: the read leaves out what it could not judge, by `copy_freshness.withheld`'s
rule (every copy in a namespace whose copy stamps were not read; where the withhold cards
were not, each namespace's last whole answer serves for up to `WITHHOLD_CARDS_STALE_S`, and
a namespace with none leaves out every document with a `source:` tag), and notes
`copy_stamps_unread` or `source_withhold_unread` in its `degraded`. A links-audit state that
cannot be read serves every extractor link as a lead and notes `extractor_links_lead`.
`ReadScope.digest` hashes all of it, so the rows cache never serves one caller's rows to
another. Every namespace the scope reads counts as one the reply serves from
(`request_work.note_served`), cache hits included.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
from typing import Any

from server.auth import authz
from server.auth.context import current_auth
from server.auth.fail_closed import note_answered_unverified
from server.core import ch, label_scope, naming, request_work
from server.core.errors import AuthInsufficientError
from server.identity.app.namespace_ontology import load_relations
from server.knowledge.app import copy_freshness, field_masking
from server.observability import degradations
from server.operations.base import Role
from server.settings import settings
from server.tracker.domain import store_loom
from server.tracker.domain.contract import ContractFailed
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.namespaces import TrackerNamespace
from server.tracker.domain.scope import ReadScope


def configured(cfg: TrackerNamespace) -> bool:
    """A binding on Loom's store is configured once its stored spec parses."""
    return cfg.store_spec is not None


async def ensure(cfg: TrackerNamespace) -> None:
    """The contract check of a binding on Loom's store: its stored spec parses. Its report
    follows from the spec (`store_loom.report`); nothing is read."""
    if cfg.store_spec is None:
        raise ContractFailed(f"{cfg.source}: store_spec does not parse")


async def read_scope(cfg: TrackerNamespace, *, counts: bool = False) -> ReadScope:
    """What the current caller reads of `cfg`'s binding. Raises `TrackerUnavailable` with
    no signed-in caller where auth is required (a worker never reads one), when a read
    namespace's grant could not be verified, and when a field class is hidden from the
    request in a read namespace it views; where it is hidden only in namespaces whose
    classes were read while a role could not be, the 503 `field_classes_unavailable` of
    `field_masking.refuse_hidden` passes through instead. With `counts` the scope is for
    statements that select counts and no value, and is built for such a request too."""
    from server.identity.app import namespace_classification

    if current_auth() is None and settings.auth_required:
        raise TrackerUnavailable(
            "a tracker binding on Loom's store reads only for a signed-in caller"
        )
    spec = cfg.store_spec
    if spec is None:
        raise TrackerUnavailable("the binding's stored spec does not parse")
    verdicts = await asyncio.gather(
        *(authz.row_reach(cfg.org, ns, Role.VIEWER) for ns in spec.read_namespaces)
    )
    if any(v is None for v in verdicts):
        note_answered_unverified()
        raise TrackerUnavailable("the binding's read namespaces could not be verified")
    readable = sorted(ns for ns, ok in zip(spec.read_namespaces, verdicts, strict=True) if ok)
    if readable and not counts:
        await _refuse_hidden_class(cfg.org, readable)
    label_params: dict[str, Any] = {}
    shadows: list[str] = []
    label_sql = "0"
    if readable:  # the label condition has no form for no target
        label = await label_scope.scope(cfg.org, readable)
        label_sql = label_scope.namespaces_sql(label, label_params, prefix="lgs")
        # the shadows the condition admits, a capped one with no listed set among them
        shadows = sorted(label_scope.reads_shadows(label, readable))
    flags = await asyncio.gather(
        *(namespace_classification.is_restricted(cfg.org, ns) for ns in readable)
    )
    restricted = [ns for ns, flag in zip(readable, flags, strict=True) if flag]
    strong: list[tuple[str, str]] = []
    rules: tuple[str, ...] = ()
    held = copy_freshness.Withheld()
    if readable:
        strong, rules, held = await asyncio.gather(
            _strong_extractors(cfg.org, [*readable, *shadows]),
            _rule_names(cfg.org, readable),
            # a shadow's name is reserved, and so answered empty with no read
            copy_freshness.withheld(cfg.org, readable),
        )
    # and no document a read of the namespaces withholds now: a copy of an assigned source
    # nobody verified within the bound, or a document of a native source withheld there
    if held_sql := held.sql(label_params):
        label_sql = f"({label_sql}) AND {held_sql}"
    # a restricted namespace's shadow holds its private items too
    private = sorted({*restricted, *(s for s in shadows if naming.target_of(s) in restricted)})
    prefixes: dict[str, tuple[str, ...]] = {
        family: store_loom.address_prefixes(fs.address, cfg.repos)
        for family, fs in (spec.kinds or {}).items()
    }
    params = {
        "lg_org": cfg.org,
        "lg_ns_all": [*readable, *shadows],
        "lg_restricted": private,
        "lg_strong_extractors": strong,
        "lg_rule_names": list(rules),
        **label_params,
        **store_loom.read_params(spec, prefixes),
    }
    material = [
        store_loom.spec_digest(spec),
        readable,
        shadows,
        label_sql,
        sorted(label_params.items()),
        restricted,
        strong,
        rules,
        list(cfg.repos),
    ]
    digest = hashlib.sha256(json.dumps(material, default=str).encode()).hexdigest()[:16]
    # The run's record of its reads labels the reply from these. The statements select no
    # row's label columns, so each counts with every label a row of it may carry.
    for ns in (*readable, *shadows):
        request_work.note_served(ns)
    return ReadScope(
        digest,
        tuple(readable),
        tuple(restricted),
        tuple(shadows),
        label_sql,
        prefixes,
        params,
        rules,
        decides=any(held.needs_tags(ns) for ns in held.namespaces),
    )


async def _refuse_hidden_class(org: str, readable: list[str]) -> None:
    """Refuse a read of rows where a field class is hidden from the request in a read
    namespace it views: the statements project titles, text and facet values in SQL and
    mask none. The error's text names the namespace and the class, and the note holds it
    up to a note's bound. The refusal is raised outside the handler, so it carries no
    cause: a reader that classifies a tracker error by its chain reads a tracker that
    cannot serve, not a connection that failed. A 403 of `field_masking.refuse_hidden`
    refuses the read whatever its text. Its 503 passes through and leaves no note: the
    reader of the scope raises it on as the cause of a read scope that cannot be read
    (`SourceBase.read_scope`)."""
    try:
        await field_masking.refuse_hidden(org, readable, "a tracker read")
    except AuthInsufficientError as e:
        text = e.message
    else:
        return
    degradations.partial("tracker", "field_class_not_granted", text)
    raise TrackerUnavailable(text)


async def _strong_extractors(org: str, namespaces: list[str]) -> list[tuple[str, str]]:
    """The `(namespace, asserter)` extractor versions whose links serve strong in
    `namespaces`, as a links read over them serves them: every other extractor's link is
    a lead, so no edge. An empty list when every one is (`item_links_read.EVERY_EXTRACTOR`)."""
    from server.knowledge.app import link_audits
    from server.knowledge.app.item_links_read import StrongOnly

    downgraded = await link_audits.downgrade_for(org, namespaces)
    return sorted(downgraded.pairs) if isinstance(downgraded, StrongOnly) else []


async def _rule_names(org: str, namespaces: list[str]) -> tuple[str, ...]:
    """The derived rules' names of the read namespaces' registries: a rule's links are
    computed at read, so no row stored under one is a link, whichever read finds it."""
    registries = await asyncio.gather(*(load_relations(org, ns) for ns in namespaces))
    return tuple(sorted({name for ix in registries for name in ix.derived_names}))


async def query_rows(
    sql: str,
    params: dict[str, Any],
    *,
    scope: ReadScope,
    tag: str,
    max_execution_s: float | None,
    query_settings: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """A projected statement's rows, read with Loom's own client under the scope's values,
    tagged after the request's operation, so the query log counts them as its own; a
    decision statement where the scope carries a native withhold (`ReadScope.decides`)."""
    limit = max_execution_s or settings.tracker_live_text_budget_ms / 1000
    decision = ch.decision_reads() if scope.decides else contextlib.nullcontext()
    with ch.query_step_tag(f"tracker.loom_store.{tag}"), decision:
        rows: list[dict[str, Any]] = await ch.get_client().query_all(
            sql,
            {**params, **scope.params},
            settings={"max_execution_time": limit, **(query_settings or {})},
        )
    return rows


__all__ = ["configured", "ensure", "query_rows", "read_scope"]
