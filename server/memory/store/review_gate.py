"""The read of a namespace's review rule and memory protection a commit function makes
before its commit section, and the writer it judges. The composition root supplies the
writer: the store cannot read the request's token."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from itertools import groupby
from operator import itemgetter
from typing import Any, NamedTuple

from server.core import pg, pg_registry
from server.core.ch import decision_reads
from server.core.error_summary import error_summary
from server.core.errors import OverloadedError
from server.core.repo_base import _CHClient, _default_client
from server.memory.domain import review_policy
from server.memory.domain.proposal_review import is_automatic, rule_scope
from server.memory.domain.protection import Protection, rule_on
from server.memory.domain.review_policy import NamespaceRules, Rules
from server.memory.store import protection_gate
from server.memory.store.sql import _SEQUENTIAL

log = logging.getLogger("loom.memory.review_gate")

_writer: Callable[[], str] | None = None
_own_admin: Callable[[str, str], Awaitable[bool]] | None = None


def use_admin_check(check: Callable[[str, str], Awaitable[bool]]) -> None:
    """The composition root supplies the request check. No role comes from a row."""
    global _own_admin
    _own_admin = check


async def rule_for(org: str, namespace: str, actor: str, rules: NamespaceRules) -> str:
    """The review rule for this writer. Check admin access only where required."""
    if is_automatic():
        return review_policy.WRITER_PROPOSALS if rules.writer_proposals else rules.review
    if rules.writer_proposals and (
        not review_policy.is_person(actor)
        or _own_admin is None
        or not await _own_admin(org, namespace)
    ):
        return review_policy.WRITER_PROPOSALS
    return "" if review_policy.is_person(actor) else rules.review


def use_writer(writer: Callable[[], str] | None) -> None:
    """Hand in the request's writer (`server.wiring.wire`)."""
    global _writer
    _writer = writer


def writer() -> str:
    """Who the request writes as; '' where nothing is wired, which is not a person."""
    return _writer() if _writer is not None else ""


async def read(
    ch: _CHClient, org: str, namespaces: Sequence[str], *, current: bool = True
) -> dict[str, NamespaceRules]:
    """The stored rules of each of `namespaces`, read from a replica that has every change
    of them (under the Postgres authority, from the registry's head). Without `current`,
    for a read that shows a rule and judges nothing, from whichever replica answers."""
    if pg.enabled():
        rows = await pg_registry.select(
            ("namespace", "review_policy", "memory_protection", "writer_proposals"),
            "org = $1 AND namespace = ANY($2::text[])",
            org,
            list(namespaces),
        )
    else:
        rows = await ch.query_all(
            "SELECT namespace, toString(review_policy) AS review_policy, "
            "toString(memory_protection) AS memory_protection, "
            "toString(writer_proposals) AS writer_proposals "
            "FROM loom.namespaces FINAL "
            "WHERE org = {org:String} AND namespace IN {namespaces:Array(String)} "
            "LIMIT {n:UInt32} " + (_SEQUENTIAL if current else ""),
            params={"org": org, "namespaces": list(namespaces), "n": len(namespaces)},
        )
    found = {
        str(r["namespace"]): NamespaceRules(
            str(r["review_policy"]), str(r["memory_protection"]), str(r["writer_proposals"])
        )
        for r in rows
    }
    return {namespace: found.get(namespace, NamespaceRules()) for namespace in namespaces}


async def _read_or_refuse(
    ch: _CHClient, org: str, namespaces: Sequence[str]
) -> dict[tuple[str, str], NamespaceRules]:
    """`read` by (org, namespace), refusing the write with 503 when it fails: an unread rule
    stores nothing."""
    try:
        with decision_reads():
            got = await read(ch, org, namespaces)
    except Exception as e:  # an unread rule refuses the write
        log.warning("namespace rules read failed: %s", error_summary(e))
        raise OverloadedError(review_policy.RULE_UNREAD, retry_after_s=1) from e
    return {(org, namespace): rules for namespace, rules in got.items()}


async def rule_of(ch: _CHClient, org: str, namespace: str) -> dict[tuple[str, str], NamespaceRules]:
    """The rules of one namespace, for an operation that decides on them before its commit.
    A pass of an operation (`review_policy.known`) holds the answer, so neither a later step
    nor the commit check of its writes reads them a second time. A failed read refuses the
    write with 503."""
    scope = (org, namespace)
    known = review_policy.known_rules()
    if scope in known:
        return {scope: known[scope]}
    rules = await _read_or_refuse(ch, org, [namespace])
    review_policy.keep(rules)
    return rules


async def writer_rule(
    ch: _CHClient,
    org: str,
    namespace: str,
    user_id: str,
    session_id: str,
    *,
    dry_run: bool = False,
) -> str:
    """The review rule `namespace` holds the request's writer to for a write under
    `user_id` and `session_id`: '' where the rule decides nothing of that write
    (`review_policy.decides`), else as `rule_for` reads it for `writer()`. A failed read
    refuses with 503 (`rule_of`)."""
    if not review_policy.decides(user_id, session_id, dry_run=dry_run):
        return ""
    scope = org, namespace
    rules = await rule_of(ch, *scope)
    return await rule_for(*scope, writer(), rules[scope])


def _asked(rows: Sequence[Mapping[str, Any]]) -> set[tuple[str, str]]:
    """Every shared write needs the current rules, including a person's own call. A row of a
    derived shadow needs its target's: what `memory.set` refuses before its commit is
    refused there for every other write that carries a label."""
    if review_policy.restoring_now():
        return set()
    return {rule_scope(row) for row in rows if review_policy.candidate(row)}


def orgs_asked(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """The organisations `rules_for` reads a rule in for this batch."""
    return sorted({org for org, _ in _asked(rows) | protection_gate.asked(rows)})


class CommitRules(NamedTuple):
    """What the commit check of a batch judges it by: the review rules
    (`review_policy.enforce_policy`) and the protection
    (`protection.enforce_protection`)."""

    review: Rules
    protection: Protection


async def rules_for(
    rows: Sequence[Mapping[str, Any]], *, writer: str, ch: _CHClient | None
) -> CommitRules:
    """The rules of every namespace whose review rule or protection judges the batch, for
    the commit check. The rules an operation already read (`review_policy.known`) are used
    as they are; the rest are read, one statement an organisation for both, through `ch`
    (the process's client when None). A failed read refuses the write with 503. It is never
    cached: a rule turned on holds for the next write."""
    reviewed, guarded = _asked(rows), protection_gate.asked(rows)
    known = {} if is_automatic() else review_policy.known_rules()
    rules = {scope: known[scope] for scope in reviewed | guarded if scope in known}
    unread = sorted((reviewed | guarded) - rules.keys())
    for org, scopes in groupby(unread, key=itemgetter(0)):
        rules |= await _read_or_refuse(ch or _default_client(), org, [n for _, n in scopes])
    return CommitRules(
        {scope: await rule_for(*scope, writer, rules[scope]) for scope in reviewed},
        frozenset(scope for scope in guarded if rule_on(rules[scope].protection)),
    )
