"""Fact proposals: written for trial, decided on graded outcomes.

A proposal is a `loom.memory` row with `status='proposed'`. The served set
leaves it out (`temporal_sql.SERVED_STATUSES`); a read that passes
`include_proposed` gets it, and a run that relies on it names it in
`run.complete(memories_used=…)`. When a run is graded (`run.grade`), every
proposal among its `memories_used` gains a pass or a fail. The counts are
derived, never stored: `graded_counts` reads them from `loom.agent_runs`,
where a regrade replaces the run's verdict, so a count can never drift from
the grades it was made of.

An authenticated human administrator independent of the proposer accepts with
`memory.proposal_decide`; on a single-user server only this machine reaches, the one user
does, from the HTTP op transport, with no proposer to be independent of
(`reviewers.Reviewer.single_user`), and its audit rows say `single_user`. The namespace's
automatic policy only rejects proposals at `reject_after_fails` fails (0 = never). Pass
thresholds mark a proposal ready for review. A decision writes a full version and mirrors
its status onto embeddings.

Where the regression suite that covers a proposal's key is required, an acceptance
also needs the suite's checks satisfied for the exact content accepted, at the suite's
current revision (`_required_checks`). Satisfied checks accept nothing: every other
refusal still applies.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Literal

from fastapi import HTTPException

from server.core.ch import sequential_reads
from server.core.errors import ChecksRequiredError, ValidationError
from server.core.hashing import hash_text, sha256_value
from server.core.repo_base import query_all_sliced
from server.identity.app.reviewers import NotAReviewer, Reviewer, reviewer_subjects
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, scope_and
from server.knowledge.app import suite_checks
from server.knowledge.domain import citation_pointer
from server.memory.app import webhooks
from server.memory.domain import proposal_triage as triage
from server.memory.domain.proposal_policy import ProposalPolicy, parse_policy
from server.memory.domain.trust import hash_is_set
from server.settings import settings

log = logging.getLogger(__name__)

PROPOSED = "proposed"
Decision = Literal["accept", "reject"]


async def _accepting_reviewer(org: str, namespace: str, actor: str) -> Reviewer:
    """The caller accepting a proposal (`reviewer_subjects`), internal
    callers included. Every refusal is one answer: it does not say which test failed."""
    try:
        return await reviewer_subjects(org, namespace, actor)
    except NotAReviewer as e:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "AUTH_INSUFFICIENT",
                "message": "A human administrator must review the proposal.",
            },
        ) from e


_POLICY_CACHE: dict[tuple[str, str], tuple[float, ProposalPolicy]] = {}


async def policy_for(
    org: str, namespace: str, *, ch: Any = None, fresh: bool = False
) -> ProposalPolicy:
    """The namespace's policy, cached a minute per process (`fresh` skips the
    cache: a decision path reads the owner's current rule)."""
    key = (org, namespace)
    hit = _POLICY_CACHE.get(key)
    now = time.monotonic()
    if hit is not None and not fresh and now - hit[0] < settings.memory_proposals_policy_ttl_s:
        return hit[1]
    if ch is None:
        from server.core.ch import get_client

        ch = get_client()
    try:
        row = await ch.query_one(
            """
            SELECT proposal_policy FROM loom.namespaces FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
            LIMIT 1
            """,
            params={"org": org, "ns": namespace},
        )
    except Exception as e:  # noqa: BLE001 — unreadable reads as manual
        log.warning("proposals: policy read failed for %s/%s: %s", org, namespace, e)
        return ProposalPolicy()
    policy = parse_policy((row or {}).get("proposal_policy"))
    _POLICY_CACHE[key] = (now, policy)
    return policy


def invalidate_policy(org: str, namespace: str) -> None:
    _POLICY_CACHE.pop((org, namespace), None)


@dataclass(frozen=True)
class GradedCounts:
    """The graded runs of one key: the passes and fails of the runs that started at or
    after the key's floor, the newest grade among them, and the runs before the floor,
    which are set aside."""

    passes: int = 0
    fails: int = 0
    last_graded_at: str = ""
    set_aside: int = 0


# A run counts when it started in the floor's second or later: a version's write time
# holds whole seconds. The floor of a key with none is 0, which every run is at or after.
_GRADED_COUNTS_SQL = """
    WITH {pairs:Array(Tuple(String, UInt32))} AS pairs,
         arrayMap(p -> p.1, pairs) AS ks, arrayMap(p -> p.2, pairs) AS fs
    SELECT key,
           countIf(grade = 'pass' AND at >= floor) AS passes,
           countIf(grade = 'fail' AND at >= floor) AS fails,
           countIf(at < floor) AS set_aside,
           toString(maxIf(graded_at, at >= floor)) AS last_graded_at
    FROM (
        SELECT key, grade, graded_at, toUnixTimestamp(started_at) AS at,
               fs[indexOf(ks, key)] AS floor
        FROM loom.agent_runs FINAL
        ARRAY JOIN memories_used AS key
        WHERE org = {org:String} AND namespace = {ns:String}
          AND grade IN ('pass', 'fail') AND has(ks, key)"""


async def graded_counts(
    ch: Any,
    org: str,
    namespace: str,
    keys: list[str],
    scope: ReadFilters,
    *,
    floors: Mapping[str, int] | None = None,
) -> dict[str, GradedCounts]:
    """Graded runs inside `scope` that relied on each key: `memories_used` of every
    such run with a pass / fail grade. A run counts once per key. `floors` gives, in
    epoch seconds, when the current text of a key's proposal was written (`text_floors`):
    a run that started before it is set aside and counts as neither a pass nor a fail.
    Each key is bound with its floor, a slice at a time, so a full listing of long keys
    stays under the field limit; a key is in one slice, which answers its whole count."""
    wanted = sorted({k for k in keys if k})
    if not wanted:
        return {}
    pairs = [(k, int((floors or {}).get(k, 0))) for k in wanted]
    params: dict[str, Any] = {"org": org, "ns": namespace, "pairs": pairs}
    sql = f"{_GRADED_COUNTS_SQL}{scope_and(scope, params)}\n    )\n    GROUP BY key"
    rows = await query_all_sliced(ch, sql, params, "pairs")
    return {
        str(r["key"]): GradedCounts(
            passes=int(r.get("passes") or 0),
            fails=int(r.get("fails") or 0),
            last_graded_at=str(r.get("last_graded_at") or ""),
            set_aside=int(r.get("set_aside") or 0),
        )
        for r in rows
    }


async def text_floors(
    ch: Any, org: str, namespace: str, rows: Iterable[Mapping[str, Any]]
) -> dict[str, int]:
    """For each key of the pending `rows` that held other text before, the floor of its
    graded counts in epoch seconds: when the row's current text was first written in its
    present unbroken run of versions (`proposals_repo.text_floors`). Each row names its
    `agent`, `user_id`, `session_id`, `memory_key` and stored `content_sha256`. A key
    that never held other text has no entry, and neither has a row with no stored hash:
    every run of such a key counts. The graded counts are by key, so when several pending
    rows share one the latest floor among them decides. A history that cannot be read
    raises: counts of unknown text are not served."""
    from server.memory.store import proposals as proposals_repo

    identities = sorted(
        {
            (str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"]), sha)
            for r in rows
            # A fixed-width hash read as text keeps its padding.
            if hash_is_set(sha := hash_text(r.get("content_sha256")).rstrip("\x00"))
        }
    )
    floors: dict[str, int] = {}
    # A key's rows may fall in two slices of the read, so the latest is taken here.
    for key, floor in await proposals_repo.text_floors(ch, org, namespace, identities):
        floors[key] = max(floors.get(key, 0), floor)
    return floors


def policy_verdict(policy: ProposalPolicy, counts: GradedCounts) -> Decision | None:
    """What the policy's thresholds say about one proposal (whatever the
    mode — `memory.proposals` shows it as `ready`). Rejection is checked
    first: a proposal that crossed the fail limit is never accepted."""
    if policy.reject_after_fails and counts.fails >= policy.reject_after_fails:
        return "reject"
    if counts.passes >= policy.min_passes and counts.fails <= policy.max_fails:
        return "accept"
    return None


@dataclass
class DecideResult:
    memory_key: str
    decided: bool
    status: str  # the row's status after the call ('' when not found)
    reason: str = ""  # why nothing changed
    code: str = ""  # the name of `reason` (`proposal_triage`), '' when decided
    memory_id: str = ""  # the row decided or judged ('' when none)
    # The references an accepted row keeps to the documents it cites, as stored.
    references: list[dict[str, Any]] = field(default_factory=list)


def _undecided(
    key: str, code: str, row: Any = None, checks: suite_checks.Checks | None = None
) -> DecideResult:
    """`key` left pending under `code`; `row` is the row that was judged, when one was,
    and `checks` the checks of its content, which word `checks_required`."""
    memory_id = "" if row is None else str(row.memory_id)
    if code == triage.CHECKS_REQUIRED and checks is not None:
        reason = triage.checks_reason(
            checks.suite, checks.revision, checks.state, checks.failed, checks.unavailable
        )
    else:
        reason = triage.REASONS[code]
    return DecideResult(key, False, PROPOSED, reason, code, memory_id)


async def _required_checks(
    org: str, namespace: str, picked: dict[str, Any], decision: Decision, *, ch: Any
) -> dict[str, suite_checks.Checks]:
    """The suite checks of each picked row's content, by key, for an acceptance: the
    state of the hash an acceptance binds, under the suite that covers the key. Empty for
    a rejection, which reads no suite. Both reads are sequentially consistent, so a
    failing set or a revision another replica just wrote is seen; a read that fails
    fails the call, and nothing is accepted on checks that were not read."""
    if decision != "accept":
        return {}
    hashes = {
        key: sha256_value(row.value)
        for key, row in picked.items()
        if not isinstance(row, DecideResult)
    }
    with sequential_reads():
        read = await suite_checks.for_keys(org, namespace, list(hashes.items()), ch=ch)
    return {key: checks for (key, _), checks in read.items()}


async def decide(
    org: str,
    namespace: str,
    keys: list[str],
    decision: Decision,
    *,
    actor: str,
    reason: str = "",
    policy: ProposalPolicy | None = None,
    approved_sha256: dict[str, str] | None = None,
    ch: Any = None,
) -> list[DecideResult]:
    """Accept (→ `active`) or reject (→ `rejected`) one pending proposal under each of
    `keys`: the one whose content hash `approved_sha256` names (`_picked`).

    Only rows still `proposed` change; anything else is reported as it is.
    Each decided row is a new version carrying every column
    (`build_memory_version_row` over a whole-row read),
    mirrored onto `memory_embeddings` in the same call, with one audit insert for the
    batch (`policy`: the owner policy that decided, which each row records and which
    names no hash: it judges a key's graded record, not a text).
    A row whose value an earlier deletion refuses stays pending (`_write_unrefused`).
    An accepted proposal that recorded a contradiction while on trial enters the
    ordinary conflict flow now (`mark_peers_conflicted`)."""
    import server.memory.store as memory_repo

    reviewer = await _accepting_reviewer(org, namespace, actor) if decision == "accept" else None

    if ch is None:
        from server.core.ch import get_client

        ch = get_client()
    wanted = list(dict.fromkeys(k for k in keys if k))
    # Only a rejection by the owner policy names no text; an acceptance always does. An
    # unset hash names none: it would equal the stored hash of a row that has none.
    sent = (
        {k: sha for k, sha in (approved_sha256 or {}).items() if hash_is_set(sha)}
        if policy is None or decision == "accept"
        else None
    )
    picked = await _picked(org, namespace, wanted, sent, ch=ch)
    checks = await _required_checks(org, namespace, picked, decision, ch=ch)
    to_write: list[dict[str, Any]] = []
    decided: list[Any] = []
    out: list[DecideResult] = []
    for key in wanted:
        row = picked[key]
        if isinstance(row, DecideResult):
            out.append(row)
            continue
        code = _refusal(row, reviewer, None if sent is None else sent.get(key, ""), checks.get(key))
        if code:
            out.append(_undecided(key, code, row, checks.get(key)))
            continue
        to_write.append(_decided_version(row, decision, actor, reason))
        decided.append(row)
        out.append(
            DecideResult(
                key,
                True,
                str(to_write[-1]["status"]),
                memory_id=str(row.memory_id),
                references=_references(row, decision),
            )
        )
    to_write, decided = await _write_unrefused(to_write, decided, decision, out, ch=ch)
    if not to_write:
        return out
    if decision == "accept":
        # The accepted row is the key's first served one: a proposal may not land on a
        # key that holds a fact. A rejected proposal was never served or announced.
        await webhooks.announce([("memory.written", r) for r in to_write])
    # Every decided row, `active` included: write_versions_by_ids mirrors only
    # non-active flips, and an accepted proposal's mirror still says proposed.
    await memory_repo.mirror_status_to_embeddings(to_write, ch=ch)
    await _audit_decisions(
        org,
        namespace,
        decided,
        decision,
        checks,
        actor=actor,
        reason=reason,
        policy=policy,
        single_user=reviewer is not None and reviewer.single_user,
    )
    if decision == "accept":
        await _surface_conflicts(org, decided)
    return out


def _references(row: Any, decision: Decision) -> list[dict[str, Any]]:
    """The references the accepted `row` keeps to the documents it cites; none for a
    rejection, whose row is never served."""
    if decision != "accept":
        return []
    return citation_pointer.parse(
        str(getattr(row, "grounding", "") or ""), getattr(row, "evidence", ""), str(row.namespace)
    )


async def _write_unrefused(
    to_write: list[dict[str, Any]],
    decided: list[Any],
    decision: Decision,
    out: list[DecideResult],
    *,
    ch: Any,
) -> tuple[list[dict[str, Any]], list[Any]]:
    """Insert the decided versions and answer the ones written, beside their rows.

    The deletion fence refuses a whole insert and names no row. On that refusal the
    ledger names the rows whose value an earlier deletion refuses
    (`refusals.refused_rows`): each stays pending as `value_refused` in `out`, and the
    rest are inserted once. A refusal of that second insert means the ledger changed
    under the call, and fails it; so does a refusal the ledger attributes to no row.

    A required suite refuses a whole insert too, and names the rows it holds: a
    requirement or a revision published after `_required_checks` read. Each held row
    stays pending as `checks_required`, and the rest are inserted once."""
    import server.memory.store as memory_repo
    from server.memory.domain.proposal_review import reviewed_changes
    from server.memory.store import refusals

    async def insert(rows: list[dict[str, Any]], heads: list[Any]) -> None:
        if not rows:
            return
        with reviewed_changes(heads, rows) if decision == "accept" else nullcontext():
            await memory_repo.insert_versions_over_heads(rows, heads, ch=ch, exact=True)

    try:
        await insert(to_write, decided)
        return to_write, decided
    except ValidationError as e:
        if e.extra.get("reason") != "forgotten":
            raise
        left = {
            n: _undecided(str(decided[n].memory_key), triage.VALUE_REFUSED, decided[n])
            for n in await refusals.refused_rows(ch, to_write)
        }
        if not left:
            raise
    except ChecksRequiredError as e:
        held = {entry.identity: entry for entry in e.held}
        left = {
            n: _undecided(entry.memory_key, triage.CHECKS_REQUIRED, decided[n], _checks_of(entry))
            for n, row in enumerate(to_write)
            if (entry := held.get(memory_repo.identity_key(row))) is not None
        }
        if not left:
            raise
    at = {result.memory_key: n for n, result in enumerate(out)}
    for result in left.values():
        out[at[result.memory_key]] = result
    to_write = [row for n, row in enumerate(to_write) if n not in left]
    decided = [row for n, row in enumerate(decided) if n not in left]
    await insert(to_write, decided)
    return to_write, decided


def _checks_of(entry: Any) -> suite_checks.Checks:
    """The checks a held entry of a suite's refusal carries, as an acceptance words them."""
    return suite_checks.Checks(
        suite=entry.suite,
        revision=entry.revision,
        state=entry.state,
        passed=entry.passed,
        failed=entry.failed,
        unavailable=entry.unavailable,
        required=True,
    )


async def _picked(
    org: str, namespace: str, keys: list[str], sent: dict[str, str] | None, *, ch: Any
) -> dict[str, Any]:
    """For each key the whole pending row a decision is made on, or the `DecideResult`
    that leaves the key as it is. `sent` maps a key to the hash its reviewer read; None
    for a decision that names no text (`proposal_triage.pick`).

    One strong read locates every pending head of the keys under every identity with no
    value; only the picked rows are read whole. A key with no pending row is answered
    from its newest row: `not_found`, or `not_proposed` with the status that row holds."""
    import server.memory.store as memory_repo

    cap = settings.memory_proposals_scan_cap
    heads = await memory_repo.pending_heads_by_keys(org, namespace, keys, cap=cap, ch=ch)
    if len(heads) > cap:
        raise ValidationError(
            f"memory_keys hold more than {cap} pending proposals; send fewer keys"
        )
    pending: dict[str, list[Any]] = {}
    for head in heads:
        pending.setdefault(str(head["memory_key"]), []).append(head)
    out: dict[str, Any] = {}
    chosen: dict[str, Any] = {}
    for key, of_key in pending.items():
        named, code = triage.pick(of_key, (sent or {}).get(key, ""), sent is not None)
        if named is None:
            out[key] = _undecided(key, code)
        else:
            chosen[key] = named
    whole = await memory_repo.whole_rows(org, namespace, list(chosen.values()), ch=ch)
    for key, named in chosen.items():
        row = whole.get(str(named["memory_id"]))
        # A row gone between the two reads was rewritten: the reviewer reads it again.
        out[key] = row if row is not None else _undecided(key, triage.CHANGED)
    missing = [k for k in keys if k not in out]
    if missing:
        out.update(await _not_pending(org, namespace, missing, ch=ch))
    return out


async def _not_pending(org: str, namespace: str, keys: list[str], *, ch: Any) -> dict[str, Any]:
    """The result for each key that holds no pending row, from the key's newest row."""
    import server.memory.store as memory_repo

    ident = memory_repo.Identity(
        org=org, namespace=namespace, agent="*", user_id="-", session_id="-"
    )
    rows = await memory_repo.get_many_by_keys(
        ident, keys, ch=ch, strong=True, scope=WHOLE_NAMESPACE
    )
    newest = {r.memory_key: r for r in rows}
    out: dict[str, Any] = {}
    for key in keys:
        row = newest.get(key)
        status = "" if row is None else str(getattr(row, "status", "") or "")
        if row is None:
            out[key] = DecideResult(
                key, False, "", triage.REASONS[triage.NOT_FOUND], triage.NOT_FOUND
            )
        elif status == PROPOSED:
            # Proposed after the pending heads were located: nobody read this text.
            out[key] = _undecided(key, triage.CHANGED, row)
        else:
            out[key] = DecideResult(
                key,
                False,
                status,
                f"not a proposal (status {status})",
                triage.NOT_PROPOSED,
                str(row.memory_id),
            )
    return out


def _refusal(
    row: Any,
    reviewer: Reviewer | None,
    sent: str | None,
    checks: suite_checks.Checks | None = None,
) -> str:
    """The code that leaves the picked `row` pending, '' when the decision stands.
    `reviewer` is who accepts (`_accepting_reviewer`); None for a rejection. `sent` is the
    hash the reviewer read; None for a decision that names no text. `checks` is the state
    of the row's content under the suite that covers its key, None when no suite does.

    An acceptance binds the whole value. A rejection is bound by the stored hash, which
    the listing serves, or by the hash of the served value, which a full read serves:
    the two differ for an object with a null field, which the JSON column drops.

    A required suite refuses last, after the reviewer and the hash: its checks hold an
    acceptance the other rules allow and allow none they refuse.

    The reviewer's independence of the proposer is `Reviewer.independent_of`, which an
    unknown proposer never passes but the single user always does: with one person there
    is no proposer to be independent of, and a proposal written without a token names
    none."""
    from server.core.hashing import hash_text, served_content_sha256
    from server.memory.domain.trust import is_valid_actor, subject_of

    if reviewer is not None:
        proposer = str(row.actor or "")
        known = is_valid_actor(proposer)
        if not reviewer.independent_of({subject_of(proposer)} if known else ()):
            return triage.NOT_INDEPENDENT if known else triage.PROPOSER_UNKNOWN
        if row.value_truncated or sent != sha256_value(row.value):
            return triage.CHANGED
        held = checks is not None and checks.required and checks.state != "satisfied"
        return triage.CHECKS_REQUIRED if held else ""
    if sent is None or sent == hash_text(row.content_sha256):
        return ""
    bound = not row.value_truncated and sent == served_content_sha256(row.value)
    return "" if bound else triage.CHANGED


def _decided_version(row: Any, decision: Decision, actor: str, reason: str) -> dict[str, Any]:
    """The version that records `decision` on the pending `row`."""
    import server.memory.store as memory_repo

    overrides: dict[str, Any] = {"version": memory_repo.version_over(row)}
    if decision == "reject":
        overrides.update(status="rejected", rejection_reason=(reason or "proposal rejected")[:512])
        return memory_repo.build_memory_version_row(row, **overrides)
    from server.core.datetimes import naive_utc_now
    from server.memory.domain.trust import row_content_sha256

    # An accepted proposal that met a contradiction on trial lands as a conflicted fact
    # in the same version (no re-read that a lagging replica could answer with the
    # proposal); `_surface_conflicts` flags its peers.
    overrides.update(
        status="conflicted" if getattr(row, "conflict_with", None) else "active",
        requires_review=0,
        verified_by=actor,
        verified_at=naive_utc_now(),
        verified_sha256=row_content_sha256(row),
    )
    return memory_repo.build_memory_version_row(row, **overrides)


async def _audit_decisions(
    org: str,
    namespace: str,
    rows: list[Any],
    decision: Decision,
    checks: dict[str, suite_checks.Checks],
    *,
    actor: str,
    reason: str,
    policy: ProposalPolicy | None,
    single_user: bool,
) -> None:
    """One audit row per decided row. `checks` holds the suite checks an acceptance read,
    by key: the row of a key a suite covers records the suite, its revision and the
    state the content was accepted in. `single_user` marks an acceptance by the one user
    of a single-user server, which no independent person reviewed."""
    from server.observability import audit as _audit

    # A caller's reason is kept on a rejected row (`rejection_reason`), which erasure
    # reaches; the audit row, which it does not, holds its hash and length. A policy
    # decision records the policy's mode and thresholds: configuration, not content.
    why: dict[str, Any] = (
        {"policy": policy.model_dump()}
        if policy is not None
        else {"reason": _audit.digest(reason) if reason else ""}
    )
    # One insert for the batch: its rows are audited together or not at all.
    await _audit.emit_many(
        f"memory.proposal_{decision}",
        org=org,
        namespace=namespace,
        actor=actor,
        subjects=[
            {
                "memory_key": row.memory_key,
                "memory_id": str(row.memory_id),
                "content_sha256": str(getattr(row, "content_sha256", "") or ""),
                **why,
                **({"single_user": True} if single_user else {}),
                **(
                    {"checks": {"suite": c.suite, "revision": c.revision, "state": c.state}}
                    if (c := checks.get(str(row.memory_key))) is not None
                    else {}
                ),
            }
            for row in rows
        ],
    )


async def _surface_conflicts(org: str, rows: list[Any]) -> None:
    """An accepted proposal that met a contradiction on trial is now a fact
    that contradicts others: its row landed `conflicted` (see `decide`); the
    peers are flagged and cross-linked the way `mark_peers_conflicted` does."""
    import server.memory.store as memory_repo

    def _flag(new_id: str) -> Any:
        def _update(peer: Any) -> dict[str, Any]:
            links = [str(x) for x in (peer.conflict_with or []) if x]
            return {
                "status": PROPOSED
                if str(getattr(peer, "status", "")) == PROPOSED
                else "conflicted",
                "conflict_with": links if new_id in links else [*links, new_id],
            }

        return _update

    for row in rows:
        peers = [str(p) for p in (getattr(row, "conflict_with", None) or []) if p]
        if not peers:
            continue
        try:
            await memory_repo.write_versions_by_ids(
                org, peers, _flag(str(row.memory_id)), namespace=row.namespace
            )
        except Exception as e:  # noqa: BLE001 — the decision already landed
            log.warning("proposals: conflict surfacing failed for %s: %s", row.memory_key, e)


async def apply_policy(
    org: str, namespace: str, keys: list[str], *, ch: Any = None
) -> list[tuple[str, Decision, GradedCounts]]:
    """After a grade: under an owner-set `auto` mode, reject the proposals
    among `keys` whose failed graded runs reach `reject_after_fails`
    (0 = never). It accepts nothing: `decide` takes an acceptance only from
    a human administrator who is not the proposer. The policy names no text,
    so a key that several pending proposals hold is left to a person. The
    failed runs are those of a proposal's current text, as `memory.proposals`
    counts them (`text_floors`); a history that cannot be read raises, and
    nothing is rejected. A key whose pending row the capped read did not answer
    is not judged at this grade. Returns what was rejected; nothing under
    `manual`."""
    import server.memory.store as memory_repo

    if ch is None:
        from server.core.ch import get_client

        ch = get_client()
    policy = await policy_for(org, namespace, ch=ch, fresh=True)
    if policy.mode != "auto" or not keys:
        return []
    proposed = await proposal_keys_among(ch, org, namespace, keys)
    if not proposed:
        return []
    # The pending rows under those keys, of every identity: each names the text whose
    # runs count.
    heads = await memory_repo.pending_heads_by_keys(
        org, namespace, proposed, cap=settings.memory_proposals_scan_cap, ch=ch
    )
    floors = await text_floors(ch, org, namespace, heads)
    # The read of the pending rows is capped. A key with no row in its answer has no known
    # text: counted without a floor, the fails of text it replaced would reject it.
    judged = sorted({str(h["memory_key"]) for h in heads})
    # The owner's rule judges for the namespace, whatever scope the grading request reads.
    counts = await graded_counts(ch, org, namespace, judged, WHOLE_NAMESPACE, floors=floors)
    rejected = [
        key for key in judged if policy_verdict(policy, counts.get(key, GradedCounts())) == "reject"
    ]
    if not rejected:
        return []
    results = await decide(
        org,
        namespace,
        rejected,
        "reject",
        actor="process:proposal_policy",
        reason=f"owner policy: {policy.model_dump_json()}",
        policy=policy,
        ch=ch,
    )
    return [
        (r.memory_key, "reject", counts.get(r.memory_key, GradedCounts()))
        for r in results
        if r.decided
    ]


async def proposal_keys_among(ch: Any, org: str, namespace: str, keys: list[str]) -> list[str]:
    """The keys that are live proposals now (sequentially consistent: the
    answer gates a write)."""
    import server.memory.store as memory_repo

    wanted = sorted({k for k in keys if k})
    if not wanted:
        return []
    rows = await ch.query_all(
        """
        SELECT DISTINCT memory_key FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String}
          AND memory_key IN {keys:Array(String)}
          AND tombstoned_at IS NULL AND status = 'proposed'
        """
        + (memory_repo._SEQUENTIAL if memory_repo.read_your_writes_enabled() else ""),
        params={"org": org, "ns": namespace, "keys": wanted},
    )
    return [str(r["memory_key"]) for r in rows]
