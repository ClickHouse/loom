"""The native assistant: one bounded answer under its caller's delegated identity.

A request is admitted only when the caller may read the namespace, the org makes model
calls, the namespace's assistant share of its daily model cost cap is not spent, and this
web process runs fewer than its limit of answers there. The answer reads its answer set:
that home namespace, then the namespaces the request names that the caller's gate admits
under the request's reach and its audience (docs/architecture/answer-sets.md). It runs
under a token delegated from the caller's for that answer alone (`viewer` on each
namespace of the set, the audience when one narrows it, consumer `loom-assistant`, ended
with the caller's token, subject or sign-in session), presented to Loom on every native
tool call (docs/architecture/assistant.md). Spend, slots and the ledger row stay on the
home namespace.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final, TypeGuard

import httpx
import pydantic

from server.assistant.api.models import (
    NO_OPTIONS,
    NOT_CHECKED_MAX,
    AskOptions,
    AssistantChart,
    AssistantCitation,
    AssistantCompletion,
    AssistantHistoryUsed,
    AssistantMessage,
    AssistantNotChecked,
    ChartDropped,
    Clarification,
)
from server.assistant.app import (
    agent,
    answer_record,
    citation_rows,
    completion,
    evidence,
    ledger_facts,
    outcomes,
    service,
    turn_keys,
)
from server.assistant.app import answer_set as answer_set_app
from server.assistant.domain.answer_set import (
    AnswerSet,
    HomeLeftOut,
    assemble,
    names_to_check,
)
from server.assistant.domain.limits import MAX_HISTORY, MAX_MESSAGE_CHARS
from server.assistant.domain.searched import coverage_union, searched
from server.assistant.domain.steps import host_step, step_of
from server.assistant.domain.support import NONE, UNCHECKED
from server.auth import fail_closed, reach, sharing
from server.auth.answer_tokens import ANSWER_JTI_PREFIX, is_answer_token
from server.auth.authz import CachedGate, check_authorized
from server.auth.context import principal_of
from server.auth.default_namespace import auth_off_subject
from server.auth.delegation import NothingToDelegate, delegate
from server.auth.directory import directory
from server.auth.jwt import AuthInfo, mint_token, new_jti
from server.auth.session_protection import protected_for
from server.core import request_tail, request_work, shielded, tenant_slots
from server.core.ch import query_tag, set_query_tag
from server.core.datetimes import naive_utc_now_ms, utc_now
from server.core.diagnostics import private_work
from server.core.errors import (
    AssistantSelfCallError,
    AssistantUnavailableError,
    AssistantUpstreamError,
    AuthInsufficientError,
    BackendUnavailableError,
    LoomServerError,
    OverloadedError,
    RateLimitedError,
    ValidationError,
    classified,
    unverified_class,
)
from server.core.listed_names import quoted_name
from server.core.quotes import QUOTED_KINDS
from server.core.read_envelope import Coverage
from server.identity.domain.read_scope import token_read_narrowed
from server.knowledge.app import source_access
from server.knowledge.app.readable import readable_subset
from server.live.app import registrations
from server.live.domain.model import Operation
from server.llm.customer import ModelCallsDisabled, switched_off
from server.memory.app import run_reads
from server.observability import metrics
from server.observability.budget import operation_over_share
from server.observability.consumer import ASSISTANT_CONSUMER
from server.observability.run_context import set_ledger_run
from server.observability.traffic_class import current_traffic_class
from server.operations.base import Role
from server.settings import settings

if TYPE_CHECKING:
    from server.assistant.app.feedback import Labeler

log = logging.getLogger(__name__)

ASSISTANT_OP = "assistant.ask"
# What a request may carry, as assistant.ask's input model bounds it: its history and
# the question.
_MAX_MESSAGES = MAX_HISTORY + 1
# A refused share check (the cap is spent) is retried after this: the cap is a rolling day.
_CAP_RETRY_S = 3600  # not a setting: a hint; the cap's own window is the setting
# How long an answer's last event waits for its record (`_record`).
ANSWER_RECORD_TIMEOUT_S: Final = 2.0  # not a setting: bounds the wait before the last event

# The answers this web process runs per (org, namespace), by slot id: a replica with
# several web workers runs that many times LOOM_ASSISTANT_CONCURRENT_ANSWERS.
_running: dict[tuple[str, str], set[int]] = {}
_slot_ids = itertools.count(1)


@dataclass
class Ticket:
    """An admitted answer: where it runs, the token it reads under, and its slot."""

    org: str
    namespace: str
    # The delegated token stays out of logs and assertion representations.
    token: str = field(repr=False)
    slot: int
    # Caller-credential context (`asker_line`), which opens the native run's final user
    # message, after the cached prefix.
    asker: str
    # The namespaces it reads, `namespace` first: exactly its token's claims.
    answer_set: AnswerSet
    mirrored: bool = False
    # Whether its token reads the set's mirrors: a `mirrored` answer under the caller's
    # session protection (`answer_token`).
    reads_mirrors: bool = False
    # The request work bag current when the answer opened (the op's, or the chat route's
    # row's), which its ledger facts go to (`ledger_facts.record`).
    work: request_work.RequestWork | None = field(default=None, repr=False)
    # The `perf_counter()` the request arrived at, which its queue time counts from: taken
    # when the answer opens, since its stream may run in another task.
    received: float = field(default_factory=time.perf_counter)
    # The `perf_counter()` the answer opened at, the end of `open_answer`, which its first
    # step's time counts from.
    opened: float = field(default_factory=time.perf_counter)
    # The answer's id, minted when it opens: its turn key's lease names it.
    run_id: str = field(default_factory=agent.new_run_id)
    # Its request's turn key (`turn_keys.claim`); a claim of no key by default.
    turn: turn_keys.TurnClaim = field(default_factory=turn_keys.TurnClaim, repr=False)
    # Set once a whole answer's response holds its slot until its turn key ends (`_ended`):
    # the lease renewed through the response's tail stays inside an answer slot.
    slot_held_by_response: bool = False
    # Who the answer reads as: the caller's principal set digest (`principal_of`), from
    # which its token is delegated. It keys the catalogue the process keeps for the
    # answer's reads, so every ticket names it.
    reader_digest: str = field(kw_only=True)
    # The request's reach, its audience included; None outside a bound request.
    answer_reach: reach.Reach | None = field(default=None, kw_only=True)
    # The approved operations the answer offers, by address (`_live_operations`): none
    # under `live: false`. The answer offers `live.query` when it has any, and its live
    # citations take their titles.
    live_operations: Mapping[str, Operation] = field(default_factory=dict, kw_only=True)
    # Who asked, folded once when the answer opened, for its record; None for a mirrored
    # answer, which is never recorded, and for an asker the directory could not fold.
    asker_labeler: Labeler | None = field(default=None, repr=False, kw_only=True)

    @property
    def members(self) -> tuple[str, ...]:
        """The namespaces the answer reads, its home namespace first."""
        return self.answer_set.namespaces

    @property
    def audience_kind(self) -> reach.AudienceKind:
        """The kind of audience the answer reads for: the request's where it narrows what
        the asker reads (`_narrowed`), else `self`, the asker alone."""
        return self.answer_reach.audience.kind if _narrowed(self.answer_reach) else "self"

    def release(self) -> None:
        """Give the answer's slot back unless its response holds it
        (`slot_held_by_response`), which gives it back with `give_back_slot`; a second
        call does nothing."""
        if not self.slot_held_by_response:
            self.give_back_slot()

    def give_back_slot(self) -> None:
        """Give the answer's slot back, whoever holds it; a second call does nothing."""
        _give_back(self.org, self.namespace, self.slot)

    async def end_turn(self) -> None:
        """Release the turn key without a marker; after the answer completed, or a
        second time, it does nothing."""
        await turn_keys.settle(self.turn, completed=False, run_id=self.run_id)


@dataclass
class Answer:
    """What one answer produced, filled while it streams."""

    # The namespaces it read and how many requested ones it left out (`Ticket.answer_set`).
    answer_set: AnswerSet
    mirrored: bool = False
    run_id: str = ""
    text: list[str] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    state: agent.State | None = None
    # Each citation checked against this answer's structured tool receipts.
    citations: list[AssistantCitation] = field(default_factory=list)
    # How far the answer rests on returned evidence, once it ended.
    support: str = UNCHECKED
    # The op and LOOM_* names it wrote that the build neither serves nor documents.
    unknown_names: list[str] = field(default_factory=list)
    # What its searches covered, from the receipts it held when its tool loop ended.
    searched: list[str] = field(default_factory=list)
    coverage: Coverage | None = None
    # The request's id, set when the answer opens, and its wait from arrival to the
    # answer's start, set when its loop starts.
    request_id: str = ""
    queue_ms: int = 0
    # Whether the answer was asked to finish from what it holds before a hard budget, and
    # the calls it asked for after that, which were not sent.
    wrapped_up: bool = False
    not_checked: list[AssistantNotChecked] = field(default_factory=list)
    # How the answer ran (`completion.build`), set once its checks pass.
    completion: AssistantCompletion | None = None
    # The request's options this build does not read, which its last event names.
    ignored_args: list[str] = field(default_factory=list)
    # What the answer did with the caller's earlier messages to fit its history budget.
    history_used: AssistantHistoryUsed = field(default_factory=AssistantHistoryUsed)
    # The audience it was read for, as sent once stripped and lower-cased
    # (`Audience.echo`); None for the caller alone.
    audience: str | None = None
    # The `live` option it applied, as the request sent it; None when it sent none.
    live: bool | None = None
    # The charts it declared over its query results, and those left out with why, set
    # once its checks pass.
    charts: list[AssistantChart] = field(default_factory=list)
    charts_dropped: list[ChartDropped] = field(default_factory=list)
    # What it asks in place of answering, under the `clarify` option; None for an answer.
    clarification: Clarification | None = None
    # Whether its record was stored, so its run takes a label, and the note bound then
    # (`_record`); False and 0 until then and for an answer left unrecorded.
    feedback_recorded: bool = False
    feedback_note_chars: int = 0


def read_echo(answer: Answer) -> dict[str, Any]:
    """What a chat answer echoes of what it read: its set, home first, and how many named
    namespaces it left out; the audience (`Answer.audience`) and the `live` option, each
    only when one was sent."""
    answer_set = answer.answer_set
    echo: dict[str, Any] = {
        "namespaces_read": list(answer_set.namespaces),
        "namespaces_unread_count": answer_set.unread_count,
    }
    if answer.audience is not None:
        echo["audience"] = answer.audience
    if answer.live is not None:
        echo["live"] = answer.live
    return echo


def feedback_echo(answer: Answer) -> dict[str, Any]:
    """What a chat answer says of its record: whether its run takes a label, and the
    characters a note may hold then."""
    return {
        "feedback_recorded": answer.feedback_recorded,
        "feedback_note_chars": answer.feedback_note_chars,
    }


def admitted_messages(messages: Any) -> list[dict[str, Any]]:
    """The caller's `user` and `assistant` messages as text, in order, each with its
    `name` and `speaker` labels (`AssistantMessage`, the speaker filled by role when the
    caller set none). A `system` message would override the agent's instructions and a
    tool message is the native runtime's own, so both are dropped, as are files, images
    and a message with no text, none of which `history_used` counts; the last message is
    the question. More messages than a request carries, an earlier one over its length,
    or labels `AssistantMessage` refuses are the caller's `history_invalid`, named by the
    message's index in `messages`."""
    if not isinstance(messages, list):
        raise ValidationError(f"messages must be a list of at most {_MAX_MESSAGES}")
    if len(messages) > _MAX_MESSAGES:
        raise ValidationError(
            f"messages must be a list of at most {_MAX_MESSAGES}", reason="history_invalid"
        )
    # Each kept message with its index in `messages`, which an error names.
    kept: list[tuple[int, dict[str, Any]]] = []
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant"):
            continue
        content = m.get("content")
        if isinstance(content, list):  # OpenAI content parts: keep the text ones
            content = "\n".join(
                str(p.get("text", ""))
                for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            )
        if isinstance(content, str) and content.strip():
            labels = {k: m[k] for k in ("name", "speaker") if m.get(k) is not None}
            kept.append((i, {"role": m["role"], "content": content, **labels}))
    over = [i for i, m in kept if len(m["content"]) > MAX_MESSAGE_CHARS]
    if over and over[-1] == kept[-1][0] and kept[-1][1]["role"] == "user":
        raise ValidationError(
            f"the question is at most {MAX_MESSAGE_CHARS} characters", reason="question_too_long"
        )
    if over:
        raise ValidationError(
            f"messages.{over[0]}: a message is at most {MAX_MESSAGE_CHARS} characters",
            reason="history_invalid",
        )
    if not kept or kept[-1][1]["role"] != "user":
        raise ValidationError("send the question as the last message, with role user and some text")
    return [_labelled(i, m) for i, m in kept]


def _labelled(index: int, message: dict[str, Any]) -> dict[str, Any]:
    """`message`, at `index` in the caller's messages, as `AssistantMessage` reads it;
    `history_invalid` names that index and the first label it refuses."""
    try:
        return AssistantMessage.model_validate(message).model_dump()
    except pydantic.ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(part) for part in ("messages", index, *first["loc"]))
        raise ValidationError(f"{where}: {first['msg']}", reason="history_invalid") from e


def caller(auth: AuthInfo | None, org: str = "") -> AuthInfo:
    """Who an answer acts for: the presented token's principal, or with auth off the
    server's single user (`single_user`), in the asked `org` (the sign-up org where the
    request names none, as on the chat route)."""
    if auth is not None:
        return auth
    if settings.auth_actually_required():
        raise AuthInsufficientError(
            "the assistant answers as its caller: present a token", reason="no_read"
        )
    return AuthInfo(
        subject=auth_off_subject(),
        org=org or settings.self_signup_org,
        namespaces=("*",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )


def single_user(auth: AuthInfo) -> bool:
    """Whether `auth` is the auth-off single user `caller` stands in for, not a presented
    token: every verified token has an id (`jwt.token_id_of`)."""
    return not auth.token_id and not settings.auth_actually_required()


def _answer_claims(auth: AuthInfo, org: str, namespaces: tuple[str, ...]) -> AuthInfo:
    """The single user's answer token as the gate reads it: `viewer` on each of
    `namespaces` alone, in `org`, scoped so a grant above viewer never raises it
    (`authz`)."""
    viewer = Role.VIEWER.name.lower()
    return replace(
        auth,
        org=org,
        namespaces=namespaces,
        roles=(Role.VIEWER,),
        ns_roles=tuple((ns, viewer) for ns in namespaces),
    )


def refuse_org_wide(auth: AuthInfo) -> None:
    """An org-wide (`*`) token cannot ask: an answer reads one org."""
    if auth.org == "*":
        raise AuthInsufficientError(
            "an org-wide token cannot ask the assistant: an answer reads one org",
            reason="org_wide",
        )


def refuse_self_call(auth: AuthInfo) -> None:
    """ASSISTANT_SELF_CALL for an answer's own token (consumer `loom-assistant`) or any
    token delegated from one: calls go one way, so an answer never asks the assistant."""
    if is_answer_token(auth):
        raise AssistantSelfCallError("an assistant answer's token cannot ask the assistant")


async def authorize(auth: AuthInfo, org: str, namespace: str) -> None:
    """The refusals that need no model spend read: no assistant here, a token that may
    not ask, a caller without `viewer` on the home namespace under the request's bound
    reach (its audience included). A caller's rate-limit buckets are drawn after these,
    and the cost checks after them (`open_answer`)."""
    if not settings.assistant_enabled:
        raise AssistantUnavailableError("the native assistant is disabled", reason="not_configured")
    refuse_org_wide(auth)
    refuse_self_call(auth)
    # The token's own scope: an audience narrows the request's (`gates.read_scope`), and
    # the answer token carries that audience to every read itself.
    if token_read_narrowed(auth):
        raise AuthInsufficientError(
            "a token whose reads are narrower than its namespace cannot ask the assistant",
            reason="narrowed",
        )
    if auth.expires_at is not None and not (auth.session_id and auth.first_party):
        left = max(auth.expires_at - int(time.time()), 0)
        if left < int(settings.assistant_answer_ttl_s):
            raise AuthInsufficientError(
                f"the token expires in {left} s, sooner than an answer may run "
                f"({int(settings.assistant_answer_ttl_s)} s)",
                reason="token_expires_soon",
                left_s=left,
            )
    # The single user needs no token, but the answer's tool calls present one: the gate
    # decides that token, so an ask is admitted where its answer can read.
    gated = _answer_claims(auth, org, (namespace,)) if single_user(auth) else auth
    try:
        await check_authorized(gated, Role.VIEWER, org, namespace)
    except PermissionError as e:
        if isinstance(e, LoomServerError):
            raise
        log.debug("assistant refused: %s", e)
        message = f"the caller cannot read {quoted_name(namespace)} in {quoted_name(org)}"
        if getattr(e, "unverified", False):
            # A grant could not be read (`marks_unverified`): the caller may hold the read,
            # so the refusal is the server's and worth asking again, never a missing grant.
            raise AuthInsufficientError(
                message, **unverified_class("AUTH_INSUFFICIENT", True)
            ) from e
        raise AuthInsufficientError(message, reason="no_read") from e


async def asker_line(auth: AuthInfo, org: str, namespace: str) -> str:
    """One line, in fixed words, of what the caller asks with: the kind of credential, the
    role the gate gives it here and the kind of namespace. The agent reads it to answer
    "how do I…" for this caller; it carries no subject or name, and grants nothing (the
    answer's token decides every read). Run once an answer is admitted, it never refuses
    one: a check that cannot run gives the role as unknown."""
    if single_user(auth):
        return (
            "Loom, for how-to answers only: auth is off on this server, so this question "
            "comes from its single user, who needs no token or grant for a call."
        )
    try:
        role = await _gate_role(auth, org, namespace)
        place = _place(org, namespace)
    except Exception as e:  # noqa: BLE001 — the line never refuses an answer
        log.warning("the assistant could not tell the caller's role: %s", e)
        role, place = "unknown", "namespace"
    return (
        f"Loom, for how-to answers only: this question comes with {_credential(auth)}, "
        f"whose role in this {place} is {role}."
    )


def _credential(auth: AuthInfo) -> str:
    """What decides the caller's role, most specific first: a dashboard or `loom login`
    session, a token capped by the grant of the person who made it, a token whose claim
    names its role per namespace, or another token."""
    if auth.session_id and auth.first_party:
        return "a sign-in session"
    if auth.creator:
        return "a delegated token"
    if auth.has_ns_roles():
        return "a scoped token"
    return "a token"


async def _gate_role(auth: AuthInfo, org: str, namespace: str) -> str:
    """The highest role the gate gives the caller here, from the cached grant maps the
    listings use: viewer already passed; `unknown` when a check was refused because a
    read it needed failed, not for the role."""
    gate = CachedGate(auth, org)
    for role in (Role.ADMIN, Role.WRITER):
        try:
            if await gate.admits(namespace, role):
                return role.name.lower()
        except BackendUnavailableError:  # a read the gate needs failed (a 503): role unknown
            return "unknown"
        if fail_closed.unreadable():
            return "unknown"
    return "viewer"


def _place(org: str, namespace: str) -> str:
    """The kind of namespace, which decides who can change a role in it: by name for a
    collection, then the directory's cached classification (no read)."""
    if sharing.is_personal(namespace):
        return "personal collection"
    if sharing.is_collection(namespace):
        return "collection"
    if directory().is_restricted_cached(org, namespace):
        return "restricted namespace"
    return "namespace"


async def _afford(org: str, namespace: str) -> None:
    """Refuse unconfigured models, a disabled org or an unreadable or spent share."""
    reason = service.configuration_error()
    if reason in service.TOKEN_STATE_REASONS:
        # It clears once this process next reads the token state from ClickHouse, so a
        # client may ask again: not an operator's fix.
        raise AssistantUnavailableError(
            "the native assistant cannot answer",
            reason=reason,
            category="dependency",
            retryable=True,
            retry_after_s=5,
        )
    if reason:
        raise AssistantUnavailableError("the native assistant cannot answer", reason=reason)
    if await switched_off(org):
        raise ModelCallsDisabled(f"model calls are switched off for org {quoted_name(org)}")
    share = float(settings.assistant_budget_share)
    try:
        over = await operation_over_share(org, namespace, operation=ASSISTANT_OP, share=share)
    except Exception as e:  # any failed read refuses: an unreadable spend is never under the cap
        log.warning("reading the assistant's spend in %s/%s failed: %s", org, namespace, e)
        # Refused before anything is spent: asking again may succeed, on the op as well.
        raise BackendUnavailableError(
            f"the assistant's spend in {namespace!r} could not be read: ask again shortly",
            operation=ASSISTANT_OP,
            reason="spend_unread",
            retryable=True,
        ) from e
    if over:
        raise RateLimitedError(
            f"the assistant's share of {namespace!r}'s daily model cost cap is spent",
            retry_after_s=_CAP_RETRY_S,
            reason="daily_cap",
        )


def _narrowed(answer_reach: reach.Reach | None) -> TypeGuard[reach.Reach]:
    """Whether the request's audience cuts what the asker reads (`Reach.narrowed`): the
    answer then reads for that audience, under a token bound to it, and reads no mirror."""
    return answer_reach is not None and answer_reach.narrowed


async def answer_token(
    auth: AuthInfo,
    org: str,
    candidates: tuple[str, ...],
    readable: Sequence[str],
    *,
    mirrored: bool = False,
    answer_reach: reach.Reach | None = None,
) -> tuple[str, AnswerSet]:
    """The token one answer's tool calls read under, and the set it holds: delegated from
    the caller's, `viewer` on each `readable` candidate the delegation carries and on
    nothing else, no longer-lived than an answer may run, and ended with the caller's
    token, subject or sign-in session. A candidate the delegation cannot carry is left
    out and counted, as an unreadable one is; the home namespace (`candidates[0]`) left
    out refuses, `no_read`. Under a narrowed audience the token carries it, so every
    tool read is answered for it. The auth-off single user has no token to delegate from:
    its answer's token is minted with the same roles, namespaces and lifetime
    (`_answer_claims`). Either token carries the answer's traffic class, so its tool
    calls run in the class the answer was classed in. An answer reads mirrored
    lists as its caller does: as the person the caller's token reads as
    (`reads_as_creator`), or, for a bot's own token, through the labels the bot's row
    declares (`reads_as_bot`). It reads its creator's live accounts (`live_accounts`) only
    where the caller's token does and the answer reads as that token's person."""
    audience = answer_reach.audience.wire() if _narrowed(answer_reach) else ""
    jti = f"{ANSWER_JTI_PREFIX}{new_jti()}"
    claimed = current_traffic_class() or None
    # The asking credential's kind: an answer's writes follow its asker's label rules.
    kind = run_reads.credential_kind(auth)
    if single_user(auth):
        answer_set = assemble(candidates, readable, audience=audience)
        claims = _answer_claims(auth, org, answer_set.namespaces)
        token = mint_token(
            claims.subject,
            claims.org,
            list(claims.namespaces),
            [r.name.lower() for r in claims.roles],
            ns_roles=dict(claims.ns_roles),
            ttl_seconds=int(settings.assistant_answer_ttl_s),
            is_service_account=auth.is_service_account,
            consumer=ASSISTANT_CONSUMER,
            jti=jti,
            session_protection=protected_for(auth),
            traffic_class=claimed,
            credential_kind=kind,
            aud_principal=audience,
        )
        return token, answer_set
    try:
        delegated = await delegate(
            auth,
            org=org,
            requested=dict.fromkeys(readable, "viewer"),
            scoped=True,
            ttl_seconds=int(settings.assistant_answer_ttl_s),
            is_service_account=auth.is_service_account,
            credential_kind=kind,
            ends_with_session=True,
            skip_refused=True,
        )
        answer_set = assemble(candidates, delegated.namespaces, audience=audience)
    except (NothingToDelegate, HomeLeftOut):
        # `readable` asks for the home namespace first, so a delegation that carries
        # nothing left it out too: one refusal, whatever else it could carry.
        raise AuthInsufficientError(
            f"the caller cannot read {quoted_name(candidates[0])} in {quoted_name(org)}",
            reason="no_read",
        ) from None
    if audience:
        # A token bound to its parent's audience keeps it: that is the audience resolved.
        delegated = replace(delegated, aud_principal=audience)
    from server.auth.reader_identity import bot_name, reader_subject

    reader = reader_subject(auth)
    reads_as_creator = bool(reader and reader == delegated.creator)
    token = delegated.mint(
        auth.subject,
        consumer=ASSISTANT_CONSUMER,
        jti=jti,
        reads_as_creator=reads_as_creator,
        live_accounts=reads_as_creator and auth.live_accounts,
        reads_as_bot=bool(bot_name(auth)),
        session_protection=protected_for(auth),
        answer_mirrors=mirrored and protected_for(auth),
        traffic_class=claimed,
    )
    return token, answer_set


def _take_slot(org: str, namespace: str) -> int:
    """One of this web process's answers in the namespace, or OVERLOADED."""
    held = _running.setdefault((org, namespace), set())
    if len(held) >= int(settings.assistant_concurrent_answers):
        raise OverloadedError(
            f"the assistant is already answering {len(held)} questions in {namespace!r}",
            retry_after_s=5,
            reason="answer_slots",
        )
    slot = next(_slot_ids)
    held.add(slot)
    return slot


async def open_answer(
    auth: AuthInfo,
    org: str,
    namespace: str,
    *,
    turn_key: str | None = None,
    declared: Sequence[str] | None = None,
    answer_reach: reach.Reach | None = None,
    live: bool | None = None,
) -> Ticket:
    """After `authorize` and the caller's rate-limit buckets: the claim of the request's
    `turn_key` (`turn_keys.claim`), the audience's fleet gate, the answer set over
    `declared` under the request's bound reach `answer_reach`, the org's vector-scan
    admission, the cost refusals, the answer's slot, its token, its asker line and its
    folded asker, run before anything streams, so a refused request is an HTTP error and
    pays for no line; then the live operations it offers (`_live_operations`, none under
    `live: false`). A duplicate is refused first, before anything is spent. The stream
    gives the slot back (a keyed whole answer's response, once its turn key ended); so does
    `Ticket.release` on a refusal after this, and `Ticket.end_turn` releases the key."""
    # Taken before the mirror marking hides the bag (`request_work.current`).
    work = request_work.current()
    run_id = agent.new_run_id()
    turn = await turn_keys.claim(auth, org, turn_key=turn_key, run_id=run_id)
    try:
        return await _admitted(
            auth,
            org,
            namespace,
            work,
            run_id=run_id,
            turn=turn,
            declared=declared,
            answer_reach=answer_reach,
            live=live,
        )
    except BaseException:
        await turn_keys.settle(turn, completed=False, run_id=run_id)
        raise


async def _admitted(
    auth: AuthInfo,
    org: str,
    namespace: str,
    work: request_work.RequestWork | None,
    *,
    run_id: str,
    turn: turn_keys.TurnClaim,
    declared: Sequence[str] | None,
    answer_reach: reach.Reach | None,
    live: bool | None,
) -> Ticket:
    """`open_answer` once its turn key is claimed."""
    # Lazy: the feedback handlers import this module.
    from server.assistant.app import feedback

    answer_set_app.admit_audience(answer_reach)
    candidates = answer_set_app.candidates(auth, org, namespace, declared)
    names = names_to_check(candidates)
    # The single user's names are gated as its answer token is, as `authorize` gates home.
    gate = _answer_claims(auth, org, (namespace, *names)) if single_user(auth) else auth
    readable = await readable_subset(org, namespace, names, auth=gate)
    # Its memory scans come from tool calls after model calls: admitted now or refused
    # before any spend, never partway through the answer.
    tenant_slots.admit_vector_scans(org)
    # A narrowed audience reads no mirror (`reach`), so there is no mirrored answer to fix.
    mirrored = False if _narrowed(answer_reach) else await _mirror_admission(org, readable)
    # Whether the answer's token reads the mirrors: minted from this, the token never
    # reads more than the ticket says.
    reads_mirrors = mirrored and protected_for(auth)
    with private_work() if mirrored else contextlib.nullcontext():
        await _afford(org, namespace)  # spend stays on the home namespace's share
        slot = _take_slot(org, namespace)
        try:
            token, answer_set = await answer_token(
                auth,
                org,
                candidates,
                readable,
                mirrored=reads_mirrors,
                answer_reach=answer_reach,
            )
            asker = await asker_line(auth, org, namespace)
            operations = {} if live is False else await _live_operations(org, answer_set.namespaces)
            # A mirrored answer is never recorded, so its asker is not folded.
            labeler = None if mirrored else await feedback.asker_of(auth, org)
        except BaseException:
            _give_back(org, namespace, slot)
            raise
    log.debug(
        "assistant answer set: %d read, %d left out",
        len(answer_set.namespaces),
        answer_set.unread_count,
    )
    return Ticket(
        org,
        namespace,
        token,
        slot,
        asker,
        answer_set,
        mirrored,
        reads_mirrors,
        work,
        received=request_work.request_began(),
        run_id=run_id,
        turn=turn,
        reader_digest=principal_of(auth),
        answer_reach=answer_reach,
        live_operations=operations,
        asker_labeler=labeler,
    )


async def _live_operations(org: str, namespaces: Sequence[str]) -> dict[str, Operation]:
    """The approved operations an answer over `namespaces` offers, by address
    (<namespace>/<live source>/<operation>): of each live source that serves now
    (`serving_state`), those every reader of its namespace may run (an empty audience),
    so none is one the answer's token may not run. They come in the set's order, the home
    namespace first, so the operations `live.query`'s description lists before its bound
    are the home namespace's; then by source name and in operation order. Read from the
    cached registrations, then every serving one's operations in one statement. A failed
    read offers none: the answer goes on without them."""
    set_query_tag("assistant.live.offer")
    place = {namespace: i for i, namespace in enumerate(namespaces)}
    try:
        now = utc_now()
        serving = sorted(
            (
                row
                for row in await registrations.rows(org, namespaces)
                if not row.deleted
                and row.active_spec
                and registrations.serving_state(row, now)[0] == "ready"
            ),
            key=lambda row: (place[row.namespace], row.source_name),
        )
        approved = await registrations.active_operations(org, serving)
    except Exception as e:  # noqa: BLE001 — an unread live source never refuses an answer
        log.warning("reading the answer set's live operations failed: %s", e)
        return {}
    return {
        f"{row.namespace}/{row.source_name}/{op.id}": op
        for row in serving
        for op in approved.get((row.namespace, row.source_name), ())
        if not op.audience
    }


async def _mirror_admission(org: str, namespaces: Sequence[str]) -> bool:
    """Fix the answer's privacy before model work, without reading private evidence: one
    read over every readable candidate, a superset of the set the token holds, so the
    admission never under-reports."""
    if not settings.auth_actually_required():
        return False  # mirror reads require authenticated serving
    set_query_tag("assistant.mirror.admission")
    try:
        sources = await source_access.has_active_mirrored_sources(org, namespaces)
    except Exception:  # noqa: BLE001 — unknown admission must never become an ordinary answer
        request_work.mark_mirrored()
        with private_work():
            pass
        raise BackendUnavailableError(
            "the assistant's source access could not be checked"
        ) from None
    if not sources:
        return False
    if not request_work.mark_mirrored():
        raise BackendUnavailableError("the assistant's source access could not be checked")
    # Install diagnostic filters before the marked answer's first further await.
    with private_work():
        pass
    return True


def _give_back(org: str, namespace: str, slot: int) -> None:
    held = _running.get((org, namespace), set())
    held.discard(slot)
    if not held:
        _running.pop((org, namespace), None)


def _event(obj: str, run_id: str, **fields: Any) -> bytes:
    return (
        "data: " + json.dumps({"object": obj, "id": run_id, "choices": [], **fields}) + "\n\n"
    ).encode()


def _steps(answer: Answer) -> list[dict[str, Any]]:
    """The answer's steps as its events send them: `statement` only on a step that ran one."""
    steps = answer.state.steps if answer.state else []
    return [{k: v for k, v in asdict(s).items() if k != "statement" or v} for s in steps]


@dataclass
class _Progress:
    """A live answer's `loom.step` events, each holding every step so far. The first is
    timed from the answer's opening (`loom.assistant.first_step_ms`); `shown` counts the
    steps the last one held, and `writing` is set once the host's answering step is out."""

    ticket: Ticket
    answer: Answer
    shown: int = 0
    writing: bool = False

    def event(self) -> bytes:
        steps = _steps(self.answer)
        if not self.shown:
            metrics.record_assistant_first_step(request_work.ms_since(self.ticket.opened))
        self.shown = len(steps)
        return _event("loom.step", self.answer.run_id, steps=steps)


async def stream(
    ticket: Ticket,
    messages: list[dict[str, Any]],
    answer: Answer,
    *,
    live: bool = False,
    options: AskOptions = NO_OPTIONS,
) -> AsyncIterator[bytes]:
    """Provisional native output, then checked citations, the completion and the terminal
    marker; a refusal in the checks ends the stream with its error instead, and no
    completion. `options` are the request's (`AskOptions`)."""
    answer.mirrored, answer.live = ticket.mirrored, options.live
    answer.audience = ticket.answer_reach.audience.echo() if ticket.answer_reach else None
    if ticket.mirrored:
        yield b'data: {"mirrored":true}\n\n'
    chunks = _stream(ticket, messages, answer, live=live, options=options)
    try:
        while True:
            with private_work() if ticket.mirrored else contextlib.nullcontext():
                try:
                    chunk = await anext(chunks)
                except StopAsyncIteration:
                    break
            yield chunk
    finally:
        with private_work() if ticket.mirrored else contextlib.nullcontext():
            if ticket.mirrored:
                await _close_owned(chunks.aclose(), name="assistant.stream.producer")
            else:
                await chunks.aclose()


async def _close_owned(action: Awaitable[None], *, name: str) -> None:
    async def bounded() -> None:
        async with asyncio.timeout(request_tail.REQUIRED_STEP_TIMEOUT_S):
            await action

    await shielded.to_its_end(bounded(), name=name)


async def _stream(
    ticket: Ticket,
    messages: list[dict[str, Any]],
    answer: Answer,
    *,
    live: bool,
    options: AskOptions,
) -> AsyncGenerator[bytes]:
    state = agent.State(
        run_id=ticket.run_id,
        ends=asyncio.get_running_loop().time() + float(settings.assistant_answer_ttl_s),
    )
    answer.state, answer.run_id = state, state.run_id
    set_ledger_run(state.run_id)
    # The slot is taken: the wait ends and the answer starts.
    answer.queue_ms = request_work.ms_since(ticket.received)
    state.started = time.perf_counter()

    async def check(text: str) -> evidence.Checked:
        return await evidence.check(
            text,
            state.receipts,
            state.spans,
            require_quotes=options.require_quotes,
            run_id=state.run_id,
            live_operations=ticket.live_operations,
        )

    source = agent.run(
        ticket.org,
        ticket.namespace,
        ticket.token,
        ticket.asker,
        messages,
        state,
        reads_mirrors=ticket.reads_mirrors,
        reader_digest=ticket.reader_digest,
        options=options,
        members=ticket.members,
        narrowed=_narrowed(ticket.answer_reach),
        live_operations=ticket.live_operations,
        check=check,
    )
    progress = _Progress(ticket, answer)
    try:
        async with asyncio.timeout_at(state.ends):
            try:
                async with contextlib.aclosing(source):
                    async for frame in source:
                        for chunk in _relayed(frame, state, answer, progress, live=live):
                            yield chunk
            finally:
                # However the loop ended: a failed answer's row says what it searched too.
                answer.searched = searched(state.receipts)
                answer.coverage = coverage_union(state.receipts)
                if (used := state.history_used) is not None:
                    answer.history_used = AssistantHistoryUsed(**asdict(used))
            answer.prompt_tokens, answer.completion_tokens = state.input_tokens, state.output_tokens
            if live:
                yield _event("loom.text_done", answer.run_id)
            checked = await _checked(ticket, answer, require_quotes=options.require_quotes)
        # The deadline ends with the checks: one that fired while the turn key's marker
        # was written would fail an answer the marker says completed.
        async with contextlib.aclosing(_ended(ticket, answer, checked, live=live)) as ended:
            async for chunk in ended:
                yield chunk
    except TimeoutError as e:
        raise AssistantUpstreamError(
            "the answer exceeded its total deadline", reason="deadline"
        ) from e
    except httpx.HTTPStatusError as e:
        # The provider refused or failed the request: its status is what an operator acts on
        # (the HTTP route logs the field refused, `agent_http._note_refusal`, and later
        # requests leave out an effort whose field it refused). A 4xx but a timeout or a
        # rate limit refuses the request itself (a parameter, a key, a model), which the same
        # request meets again until the configuration changes.
        status = e.response.status_code
        refused = status < 500 and status not in (408, 429)
        raise AssistantUpstreamError(
            f"the model provider answered HTTP {status}",
            reason="provider_refused" if refused else "model_failed",
        ) from e
    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
        raise AssistantUpstreamError(
            "the model provider could not be reached", reason="model_failed"
        ) from e
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, IndexError) as e:
        raise AssistantUpstreamError(
            "the native assistant received an invalid provider response", reason="model_failed"
        ) from e
    finally:
        ticket.release()
        ledger_facts.record(
            ticket.work,
            answer.state,
            searched=answer.searched,
            coverage=answer.coverage,
            completion=answer.completion,
            turn_key_checked=ticket.turn.checked,
            turn_key_state=ticket.turn.state,
            answer_set=ticket.answer_set,
            audience=ticket.audience_kind,
            charts=answer.charts,
            charts_dropped=answer.charts_dropped,
        )


def _relayed(
    frame: dict[str, Any], state: agent.State, answer: Answer, progress: _Progress, *, live: bool
) -> Iterator[bytes]:
    """One frame of the native runtime as the client reads it: the `loom.step` it adds
    (`live` only), then the frame, its text kept on `answer`. A repeat and a call after the
    wrap-up did no work, so they add no step; the wrap-up adds the host's own. Calls sent
    together keep their steps before any of their frames, so the first frame of a call
    that did work sends them all. `loom.text_retry` voids the text so far: the output
    bound counts the text after it alone."""
    kind = frame.get("object")
    if kind == "loom.text_retry":
        answer.text.clear()
    elif kind in ("loom.context", "loom.tool"):
        grew = len(state.steps) > progress.shown
        if live and grew and frame.get("outcome") in ("ok", "recoverable"):
            yield progress.event()
    elif kind == "loom.wrap_up":
        state.steps.append(host_step("wrapping_up"))
        if live:
            yield progress.event()
    for choice in frame.get("choices", []):
        text = (choice.get("delta") or {}).get("content")
        if isinstance(text, str):
            # The host's own step, sent just before the first text that is not blank: a
            # turn that goes on to call tools may stream blank text first, and any other
            # text of it fails the answer.
            if live and not progress.writing and text.strip():
                progress.writing = True
                state.steps.append(host_step("answering"))
                yield progress.event()
            answer.text.append(text)
    if sum(map(len, answer.text)) > settings.assistant_max_output_chars:
        raise AssistantUpstreamError("the answer exceeded its output bound", reason="output_bound")
    answer.prompt_tokens, answer.completion_tokens = state.input_tokens, state.output_tokens
    yield ("data: " + json.dumps(frame) + "\n\n").encode()


async def _ended(
    ticket: Ticket, answer: Answer, checked: dict[str, Any], *, live: bool
) -> AsyncGenerator[bytes]:
    """The stream's last events once the answer passed its checks: a `loom.chart` per
    chart it declared, `loom.citations` with the checks' fields (`checked`) and whether
    the answer's run takes a label, `loom.done` with the answer's completion and the
    request's options it did not read (`ignored_args`), then `[DONE]`. A whole answer's
    are read and dropped: its response carries the same. The turn key's marker is written
    first (`turn_keys.complete`): a streamed answer's before `loom.citations` goes out, so
    a client that leaves once it read the answer's end finds the answer completed when it
    asks again; a whole answer's once its response was delivered. The answer's record
    (`_record`) is written once the slot went back and before `loom.citations` goes out,
    so a client that labels the run once that event arrives finds it."""
    done = completion.build(answer, turn_key_checked=ticket.turn.checked)
    try:
        if live:
            await turn_keys.complete(ticket.turn, run_id=answer.run_id)
        else:
            # Its response ends its turn key, and holds its slot as long.
            ticket.slot_held_by_response = await turn_keys.complete(
                ticket.turn, run_id=answer.run_id, then=ticket.give_back_slot
            )
    finally:
        # The slot goes back before the answer's end goes out, so the next question never
        # finds it held; a whole answer's response gives it back with its turn key.
        ticket.release()
    for chart in answer.charts:
        yield _event("loom.chart", answer.run_id, chart=chart.model_dump())
    await _record(ticket, answer)
    yield _event("loom.citations", answer.run_id, **checked, **feedback_echo(answer))
    answer.completion = done
    metrics.record_assistant_cost_status(done.cost_status)
    log.debug(
        "assistant answer done run=%s status=%s cost=%s",
        answer.run_id,
        done.cost_status,
        done.cost_usd,
    )
    ignored = {"ignored_args": answer.ignored_args} if answer.ignored_args else {}
    # No `choices`, unlike the events before it: a client may refuse any event that
    # carries them after `loom.citations` as text arriving after the final event.
    last = {"object": "loom.done", "id": answer.run_id, "completion": done.model_dump()}
    yield f"data: {json.dumps({**last, **ignored})}\n\n".encode()
    yield b"data: [DONE]\n\n"


async def _checked(ticket: Ticket, answer: Answer, *, require_quotes: bool) -> dict[str, Any]:
    """Take the final text's checks inside the answer's slot (`State.checked`), then return
    the fields of its `loom.citations` event (`_ended`): citations, support, what its
    searches covered (`searched`, `coverage`), whether it wrapped up and what it did not
    check (`not_checked`), what it did with the caller's history (`history_used`), the
    charts it left out (`charts_dropped`; its charts go out as events of their own,
    `_ended`) and accumulated tool steps. The slot goes back once the turn key ended
    (`_ended`), or with the stream on a failed check. A verified citation carries the
    display fields of the item it matched, completed from its document's live row
    (`citation_rows.fill`). A citation whose source this answer did not read, whose quote
    is not in what it read, or whose provider span quotes text its result does not hold,
    is marked with the reason, and leaves the answer unsupported unless another citation
    verified; a name the build neither serves nor documents, and that no receipt's result
    holds verbatim, is listed and makes it unsupported. Neither withholds its text, except
    under `require_quotes`: a doc, memory or live citation still unverified then refuses
    the answer, as does an answer whose checks never ran.

    A clarification (`agent.State.clarification`) is a question, not a claim: its support
    is `none`, and it carries no citation and no chart, a chart left out included. It
    gets no correction turn, so a citation or name in it that fails its check refuses
    the answer (one written in a correction turn ends the answer on its first text
    instead, `agent.run`)."""
    checked = answer.state.checked if answer.state else None
    if checked is None:
        raise AssistantUpstreamError(
            "the answer ended without its checks", reason="unverified_citation"
        )
    if require_quotes and any(c.kind in QUOTED_KINDS and not c.verified for c in checked.citations):
        raise AssistantUpstreamError(
            "the answer holds a citation without a verified quote", reason="unverified_citation"
        )
    answer.clarification = answer.state.clarification if answer.state else None
    if answer.clarification is not None and not checked.ok:
        raise AssistantUpstreamError(
            "the clarification holds a citation or name that failed its check",
            reason="unverified_citation" if checked.failures else "unknown_name",
        )
    if answer.clarification is None:
        answer.citations, answer.unknown_names = checked.citations, checked.unknown_names
        await citation_rows.fill(ticket.org, ticket.members, answer.citations)
        answer.support = evidence.support(
            "".join(answer.text),
            checked.receipts,
            answer.citations,
            unknown_names=answer.unknown_names,
        )
    else:
        answer.citations, answer.unknown_names, answer.support = [], [], NONE
    if answer.state is not None:
        answer.wrapped_up = answer.state.wrapped
        answer.not_checked = _not_checked(answer.state)
        charting = answer.state.charting
        if charting is not None and answer.clarification is None:
            answer.charts, answer.charts_dropped = list(charting.charts), charting.dropped()
            for dropped in answer.charts_dropped:
                metrics.record_assistant_chart_dropped(dropped.reason)
    return {
        "citations": [c.model_dump(mode="json") for c in answer.citations],
        "support": answer.support,
        "unknown_names": answer.unknown_names,
        "searched": answer.searched,
        "coverage": answer.coverage.model_dump(mode="json") if answer.coverage else None,
        "wrapped_up": answer.wrapped_up,
        "not_checked": [n.model_dump() for n in answer.not_checked],
        "history_used": answer.history_used.model_dump(),
        "charts_dropped": [d.model_dump() for d in answer.charts_dropped],
        "clarification": answer.clarification.model_dump() if answer.clarification else None,
        **read_echo(answer),
        "steps": _steps(answer),
    }


async def _record(ticket: Ticket, answer: Answer) -> None:
    """Write the record of an answer that streamed whole, so its run takes a label, and
    note on `answer` whether it was written, with the note bound then. A mirrored answer
    is private to its session and never recorded. A record lost to an unfolded asker, a
    live replica below the table's migration, the time bound or a failed write is logged
    and counted, and never fails the answer."""
    if answer.mirrored:
        return
    recorded = False
    if ticket.asker_labeler is None:
        metrics.record_answer_record_failure()  # the asker could not be folded
    else:
        try:
            with query_tag("assistant.answer_record"):
                async with asyncio.timeout(ANSWER_RECORD_TIMEOUT_S):
                    event = answer_record.finished_answer(ticket, answer)
                    recorded = await answer_record.record_answer(
                        event, asker=ticket.asker_labeler, answered_at=naive_utc_now_ms()
                    )
            if not recorded:
                metrics.record_answer_record_failure()
        except Exception as e:  # noqa: BLE001 — a lost answer record must not fail the answer
            log.warning("answer record not written: %s", type(e).__name__)
            metrics.record_answer_record_failure()
    answer.feedback_recorded = recorded
    answer.feedback_note_chars = settings.answer_feedback_note_chars if recorded else 0


def _not_checked(state: agent.State) -> list[AssistantNotChecked]:
    """The calls the answer asked for after its wrap-up, which were not sent, in call
    order, at most `NOT_CHECKED_MAX`, each labelled as its step would be. No check ran on
    such a call's arguments, so of the source names it sent only the strings the answer's
    catalogue lists are kept: a label holds catalogue names and fixed words, never the
    model's text."""
    cards = state.catalogue.cards if state.catalogue else ()
    names = {c.get("name") for c in cards if c.get("type") == "source"}
    listed: list[AssistantNotChecked] = []
    for record in state.calls:
        if record.outcome != "wrapped_up":
            continue
        sources = record.arguments.get("sources")
        sent = sources if isinstance(sources, list) else []
        named = [s for s in sent if isinstance(s, str) and s in names]
        step = step_of(
            record.op,
            {**record.arguments, "sources": named},
            None,
            ok=True,
            origin=record.origin,
            duration_ms=0,
        )
        listed.append(AssistantNotChecked(op=record.op, label=step.label))
        if len(listed) == NOT_CHECKED_MAX:
            break
    return listed


def error_event(e: LoomServerError) -> bytes:
    """the native runtime's failure once the stream has begun, as the error event OpenAI's streams
    send, with its reason, outcome and next step (`outcomes.with_outcome`), the `category`
    and `retryable` every coded error body carries and the HTTP status it would have had,
    so a client maps it as it maps that response."""
    status = e.status_code
    detail = {**classified(outcomes.with_outcome(e.to_detail(), status), status), "status": status}
    return f"data: {json.dumps({'error': detail})}\n\n".encode()


async def ask(
    auth: AuthInfo,
    org: str,
    namespace: str,
    messages: Any,
    *,
    options: AskOptions = NO_OPTIONS,
    request_id: str = "",
    answer_reach: reach.Reach | None = None,
) -> Answer:
    """One whole answer, for `assistant.ask`, under the request's `options` and id, over
    the namespaces `options` names besides `namespace` under the request's bound reach
    `answer_reach`."""
    kept = admitted_messages(messages)
    await authorize(auth, org, namespace)
    ticket = await open_answer(
        auth,
        org,
        namespace,
        turn_key=options.turn_key,
        declared=options.namespaces,
        answer_reach=answer_reach,
        live=options.live,
    )
    answer = Answer(ticket.answer_set, mirrored=ticket.mirrored, request_id=request_id)
    with request_tail.publication_group() as publication:
        try:
            async for _ in stream(ticket, kept, answer, options=options):
                pass
        finally:
            # A failed charge also releases the slot; a second release does nothing.
            ticket.release()
            # A completed answer's key is ended by `turn_keys.complete`; any other is
            # released.
            await ticket.end_turn()
        publication.commit()
    return answer


__all__ = [
    "ANSWER_JTI_PREFIX",
    "ASSISTANT_OP",
    "Answer",
    "Ticket",
    "authorize",
    "refuse_org_wide",
    "refuse_self_call",
    "admitted_messages",
    "answer_token",
    "ask",
    "error_event",
    "feedback_echo",
    "open_answer",
    "read_echo",
    "stream",
]
