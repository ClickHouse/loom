"""Members of a repository's code namespace write its team rows: file rules and decisions.

A code namespace (a `code-*` entry of the code-repo registry) grants its members
`viewer`: the index is read-only reference data. A repository's shared file rules live
in its primary code namespace, and every member may add them — so a member's
`memory.set` there is admitted although the op needs `writer`, and a member may revise
or delete the memories they wrote there. Nothing else widens: not another person's rows,
not pin / lock / redact, not any `code.*` op, not namespace admin, not any other
namespace kind, not a read. Admins keep their full rights through the ordinary gate,
which runs first. A private repository follows the same rule for its own members: the
member test is a live grant plus the ordinary read gate, which enforces the
restricted-namespace rules. On every repository a scoped or delegated token's claim,
and any token's write claim (`ns_write`), must also reach it, so a join never takes a
token past the claim it was minted with.

`authorize_op` is the transports' gate; `assert_own_row` is the handlers'
second check, once the row is known.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from server.auth.fail_closed import marks_unverified
from server.memory.domain.decision_schema import SCHEMA_NAME, is_decision

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

# The ops a code-namespace member may call there at `writer`. memory.set writes a new
# rule (or revises one of the member's own); memory.update / memory.delete by key act on
# the member's own rows only.
CODE_MEMBER_WRITE_OPS: frozenset[str] = frozenset({"memory.set", "memory.update", "memory.delete"})

# True for the current request when the transport admitted it through the
# member rule rather than the ordinary gate: the handler then refuses a row
# another principal wrote.
_member_write: ContextVar[bool] = ContextVar("loom_code_member_write", default=False)


def admitted_as_code_member() -> bool:
    return _member_write.get()


async def member_grant(
    auth: AuthInfo | None, op_name: str, org: str | None, namespace: str | None
) -> Role | None:
    """The grant that makes `auth` a MEMBER of the code namespace `(org, namespace)` for
    `op_name`, one a member may call there; None when it is not one.

    Member = a live grant on the namespace (the subject's own, or a service account's
    creator's — a join writes one; an org-readable read alone is not membership) AND the
    ordinary read gate passes (a restricted namespace also needs a token that names it).
    Any other namespace kind, op, or a missing identity is None. No widening for reads:
    this is asked only after the ordinary gate refused a write, and a member writes only
    where `claim_reaches` holds too."""
    from server.auth.authz import _is_code_namespace, _lookup_grant, check_authorized
    from server.core.errors import IdentityIncompleteError
    from server.operations.base import Role

    if auth is None or not org or not namespace or op_name not in CODE_MEMBER_WRITE_OPS:
        return None
    subject = str(getattr(auth, "subject", "") or "")
    if not subject or not _is_code_namespace(org, namespace):
        return None
    grant = await _lookup_grant(org, namespace, subject)
    if grant is None:
        return None
    try:
        # The read is the member's own: a platform admin's repository read is not membership.
        await check_authorized(
            auth, Role.VIEWER, org=org, namespace=namespace, allow_repository_read=False
        )
    except (PermissionError, IdentityIncompleteError):
        return None
    return grant


def claim_reaches(auth: AuthInfo, org: str, namespace: str) -> bool:
    """Whether the token's own claim reaches the namespace for a write, so a join never
    takes a token past the claim it was minted with: its write ceiling (`ceiling_role`: a
    scoped token's role map names the namespace, a delegated token's claim covers it) and
    its write claim (`ns_write`, on any token that has one, holds it; `ceiling_role` does
    not read it for a primary token)."""
    from server.auth.delegation import ceiling_role

    if ceiling_role(auth, org, namespace, write=True) is None:
        return False
    return not auth.write_namespaces or auth.can_write(org, namespace)


@marks_unverified
async def authorize_op(
    auth: AuthInfo | None, op: Any, *, org: str | None, namespace: str | None, **flags: Any
) -> None:
    """The transports' authorization: the ordinary gate at the op's role. When it
    refuses, the agent that owns the namespace is admitted to an owner's op
    (`agents.owns`), or the member rule admits the call and the request is marked so
    its handler refuses another principal's row. A member whose grant is below the op's
    role and whose token's claim leaves the repository out is told which token writes
    there: the ordinary refusal's remedies, a writer token or a join, are not theirs,
    since the grant caps a token minted for the repository below the op's role and the
    join is made. A member whose grant allows the op keeps the ordinary refusal."""
    from server.auth import agents
    from server.auth.authz import check_authorized

    _member_write.set(False)
    try:
        await check_authorized(auth, op.required_role, org=org, namespace=namespace, **flags)
    except PermissionError:
        name = str(getattr(op, "name", ""))
        if await agents.owns(auth, name, org, namespace):
            return
        grant = await member_grant(auth, name, org, namespace)
        if auth is None or not org or not namespace or grant is None:
            raise
        if not claim_reaches(auth, org, namespace):
            if grant.value < op.required_role.value:
                raise PermissionError(_claim_refusal(name, f"{org}/{namespace}")) from None
            raise
        _member_write.set(True)


def _claim_refusal(op_name: str, where: str) -> str:
    return (
        f"{op_name} on {where}: this token acts for a member of this repository, but its "
        "claim does not reach it. A member writes their own team rows there with a token "
        "whose namespaces name it (and whose write claim, if it has one, holds it); viewer "
        "there is enough."
    )


def _author(actor: str) -> str:
    for prefix in ("human:", "process:"):
        if actor.startswith(prefix):
            return actor[len(prefix) :]
    return actor


def refusal_hint(existing: Any, *, op: str) -> dict[str, Any]:
    """The structured `hint` a refused member write carries (the refusal says how to
    make it right), so any client can show who wrote the row and what a member can do
    instead. `kind` follows the pre-edit block (a row typed or tagged `decision` is a
    decision); only a typed decision changes the steps, since a newer rule supersedes a
    tagged one."""
    key = str(getattr(existing, "memory_key", "") or "")
    ns = str(getattr(existing, "namespace", "") or "")
    author = _author(str(getattr(existing, "actor", "") or "")) or "another member"
    memory_type = str(getattr(existing, "memory_type", "") or "")
    typed_decision = memory_type == SCHEMA_NAME
    decision = is_decision(memory_type, getattr(existing, "tags", None) or [])
    if typed_decision:
        # A member cannot call decision.record, and no rule is shown above a typed decision.
        # memory.update would not change the decision's record; decision.record does.
        steps = [
            f"ask {author} (who can memory.delete {key!r}) or a maintainer of {ns!r} (who "
            "can record the corrected decision with decision.record and delete this one)"
        ]
    else:
        steps = [
            f"write a corrected rule for the same file with memory.set in {ns!r} (a new key, "
            "files set, tag constraint): it is shown above this one for everyone",
            f"tell {author} or a maintainer of {ns!r}: they can memory.delete {key!r}",
        ]
    return {
        "code": "TEAM_RULE_NOT_YOURS",
        "kind": "decision" if decision else "rule",
        "author": author,
        "memory_key": key,
        "namespace": ns,
        "next": steps,
    }


def assert_own_row(existing: Any, *, op: str) -> None:
    """The second check: under the member rule, a row written by another principal (its
    server-stamped `actor`) is refused 403 — a member revises and deletes only their own
    rows — with a `hint` naming the author, the key and what the member can do instead.
    A no-op for a call the ordinary gate admitted (a maintainer), or when there is no row."""
    if existing is None or not _member_write.get():
        return
    from fastapi import HTTPException

    from server.memory.app.provenance import writer_actor

    mine = writer_actor()
    if mine and str(getattr(existing, "actor", "") or "") == mine:
        return
    hint = refusal_hint(existing, op=op)
    raise HTTPException(
        status_code=403,
        detail={
            "code": "AUTH_INSUFFICIENT",
            "message": (
                f"{op}: the team {hint['kind']} {hint['memory_key']!r} "
                f"was written by {hint['author']}; "
                "a member of this code namespace may change only the rows they wrote. "
                f"Instead: {'; or '.join(hint['next'])}."
            ),
            "hint": hint,
        },
    )
