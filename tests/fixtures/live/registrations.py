"""Builders of registrations, operations and legs, and reaches whose verdicts a test
sets, for the broker's tests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from server.core import environment_tier
from server.core.datetimes import naive_utc_now_ms
from server.live.app.reach import LiveReach
from server.live.domain.leg_identity import ReachView
from server.live.domain.model import (
    CredentialMode,
    Engine,
    Leg,
    Limits,
    Operation,
    Registration,
    Runner,
)
from server.operations.base import Role

# Stands for the time a registration is built: its last check passed just now.
_NOW = datetime.min


def registration(
    name: str = "docs",
    *,
    org: str = "acme",
    namespace: str = "team",
    engine: Engine = "native",
    credential_mode: CredentialMode = "service",
    state: str = "ready",
    max_execution_s: float = 60.0,
    max_in_flight: int = 4,
    permission_lag_s: float = 60.0,
    generation: int = 1,
    active_spec: str = "spec-1",
    check_ok_at: datetime | None = _NOW,
    owner: str = "",
) -> Registration:
    """A registration; its last passing check is now unless `check_ok_at` says when (None:
    none passed)."""
    return Registration(
        org=org,
        namespace=namespace,
        source_name=name,
        source_id=f"src-{namespace}-{name}",
        engine=engine,
        credential_mode=credential_mode,
        generation=generation,
        owner=owner,
        limits=Limits(
            max_execution_s=max_execution_s,
            max_in_flight=max_in_flight,
            permission_lag_s=permission_lag_s,
        ),
        active_spec=active_spec,
        state=state,  # type: ignore[arg-type]
        check_ok_at=naive_utc_now_ms() if check_ok_at is _NOW else check_ok_at,
    )


def stored_override(tier: str = "production", deployment_tier: str = "staging") -> str:
    """The stored form of a namespace admin's override of `tier` on a `deployment_tier`
    deployment (a registration's `tier_override`)."""
    return environment_tier.override_json(
        environment_tier.TierOverride(
            "a read-only replica",
            "human:admin@example.com",
            datetime(2026, 12, 1, 10, 0, tzinfo=UTC),
            tier,
            deployment_tier,
        )
    )


def operation(
    op_id: str = "recent", *, audience: tuple[str, ...] = (), cache_ttl_s: float | None = None
) -> Operation:
    return Operation(
        id=op_id,
        kind="query",
        title="Recent rows",
        description="The newest rows.",
        audience=audience,
        cache_ttl_s=cache_ttl_s,
    )


def leg(
    reg: Registration,
    runner: Runner,
    *,
    leg_id: str | None = None,
    op: Operation | None = None,
    params: Mapping[str, Any] | None = None,
    fields: tuple[str, ...] | None = None,
    max_rows: int | None = None,
    max_age_s: float | None = None,
) -> Leg:
    return Leg(
        id=leg_id or f"live:{reg.source_name}",
        registration=reg,
        kind="op" if op is not None else "search",
        runner=runner,
        operation=op,
        params=params or {},
        query=None if op is not None else "question",
        fields=fields,
        max_rows=max_rows,
        max_age_s=max_age_s,
    )


@dataclass(eq=False)
class ScriptedReach(LiveReach):
    """A reach whose role on each namespace is set by the test: `verdicts[namespace]`,
    else `default`; None is a reach that could not be read."""

    verdicts: dict[str, bool | None] = field(default_factory=dict)
    default: bool | None = True
    reads: list[tuple[str, Role]] = field(default_factory=list)

    async def admits(self, namespace: str, role: Role = Role.VIEWER) -> bool | None:
        self.reads.append((namespace, role))
        if self.unreadable:
            return None
        return self.verdicts.get(namespace, self.default)

    async def view(self) -> ReachView | None:
        return ReachView(
            mode=self.mode,
            person=self.person,
            bot=self.acting_bot,
            delegation_id=self.delegation_id,
            audience=self.audience,
            signed_in=bool(self.signed_in_subject) and self.signed_in_subject == self.person,
            live_creator=self.live_creator,
        )


def reach(
    *,
    org: str = "acme",
    subject: str = "alice@example.com",
    mode: str = "own",
    person: str | None = None,
    acting_bot: str = "",
    delegation_id: str = "",
    unreadable: bool = False,
    default: bool | None = True,
    reader: str = "",
    signed_in_subject: str | None = None,
    live_creator: str = "",
    **verdicts: bool | None,
) -> ScriptedReach:
    """`subject`'s reach, by default their own token as the person `subject` names, whose
    handle the directory gives as it is spelled; `reader` is whom it reads mirrored
    documents as, `signed_in_subject` whose own sign-in session it is, `reader` unless
    set, and `live_creator` whose personal agent token with `live_accounts` it is."""
    return ScriptedReach(
        org=org,
        subject=subject,
        principal=f"p-{subject}",
        unreadable=unreadable,
        reader=reader,
        signed_in_subject=reader if signed_in_subject is None else signed_in_subject,
        mode=mode,
        person=subject if person is None else person,
        acting_bot=acting_bot,
        delegation_id=delegation_id,
        live_creator=live_creator,
        verdicts=dict(verdicts),
        default=default,
    )
