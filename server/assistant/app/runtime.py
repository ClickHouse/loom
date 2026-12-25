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
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final

import httpx

from server.assistant.api.models import AssistantCitation
from server.assistant.app import (
    agent,
    answer_record,
    citation_rows,
    evidence,
    outcomes,
    service,
)
from server.assistant.app import answer_set as answer_set_app
from server.assistant.domain.answer_set import AnswerSet, HomeLeftOut, assemble
from server.assistant.domain.limits import MAX_HISTORY, MAX_MESSAGE_CHARS
from server.assistant.domain.quotes import QUOTED_KINDS
from server.assistant.domain.steps import steps_of
from server.assistant.domain.support import UNCHECKED
from server.auth import fail_closed, reach, sharing
from server.auth.answer_tokens import ANSWER_JTI_PREFIX, is_answer_token
from server.auth.authz import CachedGate, check_authorized
from server.auth.default_namespace import auth_off_subject
from server.auth.delegation import delegate
from server.auth.directory import directory
from server.auth.jwt import AuthInfo, mint_token, new_jti
from server.auth.session_protection import protected_for
from server.core import request_tail, request_work, shielded, tenant_slots
from server.core.ch import query_tag, set_query_tag
from server.core.datetimes import naive_utc_now_ms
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
from server.identity.domain.read_scope import request_read_narrowed
from server.knowledge.app import source_access
from server.live.app import registrations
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
    # Caller-credential context (`asker_line`) in the native run's system message,
    # before the supplied history.
    asker: str
    mirrored: bool = False
    # Whether its token reads the set's mirrors: a `mirrored` answer under the caller's
    # session protection (`answer_token`).
    reads_mirrors: bool = False
    # The namespaces it reads, `namespace` first: exactly its token's claims. None reads
    # `namespace` alone.
    answer_set: AnswerSet | None = None
    # The request's reach, its audience included; None outside a bound request.
    answer_reach: reach.Reach | None = None
    # The request's `live` option, as sent; and whether the answer offers `live.query`:
    # never under `live: false`, else when its set holds approved live operations.
    live: bool | None = None
    offers_live: bool = False
    # The request's citation options: one correction turn for a failed check, and whether
    # every doc, memory and live citation must carry a verified quote.
    citation_retry: bool = True
    require_quotes: bool = False
    # Who asked, folded once when the answer opened, for its record; None for a mirrored
    # answer, which is never recorded, and for an asker the directory could not fold.
    asker_labeler: Labeler | None = field(default=None, repr=False)

    @property
    def members(self) -> tuple[str, ...]:
        """The namespaces the answer reads, its home namespace first."""
        return self.answer_set.namespaces if self.answer_set else (self.namespace,)

    def release(self) -> None:
        """Give the answer's slot back; a second call does nothing."""
        _give_back(self.org, self.namespace, self.slot)


@dataclass
class Answer:
    """What one answer produced, filled while it streams."""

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
    # The namespaces it read and how many requested ones it left out (`Ticket.answer_set`).
    answer_set: AnswerSet | None = None
    # The audience it was read for, as the request sent it; None for the caller alone.
    audience: str | None = None
    # The `live` option it applied, as the request sent it; None when it sent none.
    live: bool | None = None
    # Whether its record was stored, so its run takes a label, and the note bound then
    # (`_record`); False and 0 until then and for an answer left unrecorded.
    feedback_recorded: bool = False
    feedback_note_chars: int = 0


def read_echo(answer: Answer) -> dict[str, Any]:
    """What a chat answer echoes of what it read: its set, home first, and how many named
    namespaces it left out, and the audience as sent, only when one was (none for an
    answer with no set); the `live` option, only when one was sent."""
    echo: dict[str, Any] = {} if answer.live is None else {"live": answer.live}
    sets = answer.answer_set
    if sets is None:
        return echo
    echo |= {
        "namespaces_read": list(sets.namespaces),
        "namespaces_unread_count": sets.unread_count,
    }
    if answer.audience is not None:
        echo["audience"] = answer.audience
    return echo


def feedback_echo(answer: Answer) -> dict[str, Any]:
    """What a chat answer says of its record: whether its run takes a label, and the
    characters a note may hold then."""
    return {
        "feedback_recorded": answer.feedback_recorded,
        "feedback_note_chars": answer.feedback_note_chars,
    }


def admitted_messages(messages: Any) -> list[dict[str, str]]:
    """The caller's `user` and `assistant` messages as text, in order. A `system`
    message would override the agent's instructions and a tool message is the native runtime's
    own, so both are dropped, as are files and images; the last message is the
    question."""
    if not isinstance(messages, list) or len(messages) > _MAX_MESSAGES:
        raise ValidationError(f"messages must be a list of at most {_MAX_MESSAGES}")
    kept: list[dict[str, str]] = []
    for m in messages:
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
            kept.append({"role": str(m["role"]), "content": content})
    over = [i for i, m in enumerate(kept) if len(m["content"]) > MAX_MESSAGE_CHARS]
    if over and over[-1] == len(kept) - 1 and kept[-1]["role"] == "user":
        raise ValidationError(
            f"the question is at most {MAX_MESSAGE_CHARS} characters", reason="question_too_long"
        )
    if over:
        raise ValidationError(f"a message is at most {MAX_MESSAGE_CHARS} characters")
    if not kept or kept[-1]["role"] != "user":
        raise ValidationError("send the question as the last message, with role user and some text")
    return kept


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
    if request_read_narrowed(auth):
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
    calls run in the class the answer was classed in."""
    audience = answer_reach.audience.wire() if answer_reach and answer_reach.narrowed else ""
    jti = f"{ANSWER_JTI_PREFIX}{new_jti()}"
    claimed = current_traffic_class() or None
    # The asking credential's kind: an answer's writes follow its asker's label rules.
    kind = run_reads.credential_kind(auth)
    if single_user(auth):
        sets = assemble(candidates, readable, audience=audience)
        claims = _answer_claims(auth, org, sets.namespaces)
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
        return token, sets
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
    try:
        sets = assemble(candidates, delegated.namespaces, audience=audience)
    except HomeLeftOut:
        raise AuthInsufficientError(
            f"the caller cannot read {quoted_name(candidates[0])} in {quoted_name(org)}",
            reason="no_read",
        ) from None
    if audience:
        # A token bound to its parent's audience keeps it: that is the audience resolved.
        delegated = replace(delegated, aud_principal=audience)
    from server.auth.reader_identity import reader_subject

    reader = reader_subject(auth)
    token = delegated.mint(
        auth.subject,
        consumer=ASSISTANT_CONSUMER,
        jti=jti,
        reads_as_creator=bool(reader and reader == delegated.creator),
        session_protection=protected_for(auth),
        answer_mirrors=mirrored and protected_for(auth),
        traffic_class=claimed,
    )
    return token, sets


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
    declared: Sequence[str] | None = None,
    answer_reach: reach.Reach | None = None,
    live: bool | None = None,
    citation_retry: bool = True,
    require_quotes: bool = False,
) -> Ticket:
    """After `authorize` and the caller's rate-limit buckets: the audience's fleet gate,
    the answer set over `declared` under the request's bound reach `answer_reach`, the
    org's vector-scan admission, the cost refusals, the answer's slot, its token, its asker
    line and its folded asker, run before anything streams, so a refused request is
    an HTTP error and pays for no line; then whether it offers live operations (`live` not
    false and `_holds_live_operations`). The ticket keeps the request's citation options.
    The stream gives the slot back; so does `Ticket.release` on a refusal after this."""
    # Lazy: the feedback handlers import this module.
    from server.assistant.app import feedback

    await answer_set_app.admit_audience(answer_reach)
    candidates = answer_set_app.candidates(auth, org, namespace, declared)
    # The single user's names are gated as its answer token is, as `authorize` gates home.
    gate = _answer_claims(auth, org, candidates) if single_user(auth) else auth
    readable = await answer_set_app.readable(gate, org, candidates)
    # Its memory scans come from tool calls after model calls: admitted now or refused
    # before any spend, never partway through the answer.
    tenant_slots.admit_vector_scans(org)
    # A narrowed audience reads no mirror (`reach`), so there is no mirrored answer to fix.
    narrowed = bool(answer_reach and answer_reach.narrowed)
    mirrored = False if narrowed else await _mirror_admission(org, readable)
    # Whether the answer's token reads the mirrors: minted from this, the token never
    # reads more than the ticket says.
    reads_mirrors = mirrored and protected_for(auth)
    with private_work() if mirrored else contextlib.nullcontext():
        await _afford(org, namespace)  # spend stays on the home namespace's share
        slot = _take_slot(org, namespace)
        try:
            token, sets = await answer_token(
                auth,
                org,
                candidates,
                readable,
                mirrored=reads_mirrors,
                answer_reach=answer_reach,
            )
            asker = await asker_line(auth, org, namespace)
            offers_live = live is not False and await _holds_live_operations(org, sets.namespaces)
            # A mirrored answer is never recorded, so its asker is not folded.
            labeler = None if mirrored else await feedback.asker_of(auth, org)
        except BaseException:
            _give_back(org, namespace, slot)
            raise
    log.debug("assistant answer set: %d read, %d left out", len(sets.namespaces), sets.unread_count)
    return Ticket(
        org,
        namespace,
        token,
        slot,
        asker,
        mirrored,
        reads_mirrors,
        sets,
        answer_reach,
        asker_labeler=labeler,
        live=live,
        offers_live=offers_live,
        citation_retry=citation_retry,
        require_quotes=require_quotes,
    )


async def _holds_live_operations(org: str, namespaces: Sequence[str]) -> bool:
    """Whether a namespace of the answer's set holds a live source with an approved spec,
    from the cached registrations (one read). A failed read offers no live operation: the
    answer goes on without them."""
    set_query_tag("assistant.live.offer")
    try:
        found = await registrations.rows(org, namespaces)
    except Exception as e:  # noqa: BLE001 — an unread registration list never refuses an answer
        log.warning("reading the answer set's live sources failed: %s", e)
        return False
    return any(not row.deleted and row.active_spec for row in found)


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
    receipts = answer.state.receipts if answer.state else []
    # A refusal answered as a call's result is no step the answer took.
    return [asdict(step) for step in steps_of([r.op for r in receipts if not r.refused])]


async def stream(
    ticket: Ticket,
    messages: list[dict[str, str]],
    answer: Answer,
    *,
    progress: bool = False,
) -> AsyncIterator[bytes]:
    """Provisional native output, then checked citations and the terminal marker; with
    `progress`, the steps as they run and the end of the text."""
    answer.mirrored, answer.answer_set, answer.live = (
        ticket.mirrored,
        ticket.answer_set,
        ticket.live,
    )
    answer.audience = ticket.answer_reach.audience.echo() if ticket.answer_reach else None
    if ticket.mirrored:
        yield b'data: {"mirrored":true}\n\n'
    chunks = _stream(ticket, messages, answer, progress=progress)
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
    messages: list[dict[str, str]],
    answer: Answer,
    *,
    progress: bool,
) -> AsyncGenerator[bytes]:
    state = agent.State()
    answer.state, answer.run_id = state, state.run_id
    set_ledger_run(state.run_id)
    ends_at = asyncio.get_running_loop().time() + float(settings.assistant_answer_ttl_s)

    async def check(text: str) -> evidence.Checked:
        return await evidence.check(
            text,
            state.receipts,
            state.spans,
            require_quotes=ticket.require_quotes,
            run_id=state.run_id,
        )

    source = agent.run(
        ticket.org,
        ticket.namespace,
        ticket.token,
        ticket.asker,
        messages,
        state,
        reads_mirrors=ticket.reads_mirrors,
        members=ticket.members,
        offers_live=ticket.offers_live,
        ends_at=ends_at,
        check=check,
        citation_retry=ticket.citation_retry,
        require_quotes=ticket.require_quotes,
    )
    try:
        async with asyncio.timeout_at(ends_at):
            async with contextlib.aclosing(source):
                async for frame in source:
                    if frame.get("object") == "loom.text_retry":
                        # The corrected text follows, and the output bound counts it alone.
                        answer.text.clear()
                        yield ("data: " + json.dumps(frame) + "\n\n").encode()
                        continue
                    if progress and frame.get("object") in ("loom.context", "loom.tool"):
                        yield _event("loom.step", state.run_id, steps=_steps(answer))
                    for choice in frame.get("choices", []):
                        text = (choice.get("delta") or {}).get("content")
                        if isinstance(text, str):
                            answer.text.append(text)
                    if sum(map(len, answer.text)) > settings.assistant_max_output_chars:
                        raise AssistantUpstreamError(
                            "the answer exceeded its output bound", reason="output_bound"
                        )
                    answer.prompt_tokens, answer.completion_tokens = (
                        state.input_tokens,
                        state.output_tokens,
                    )
                    yield ("data: " + json.dumps(frame) + "\n\n").encode()
            answer.prompt_tokens, answer.completion_tokens = state.input_tokens, state.output_tokens
            async with contextlib.aclosing(_ended(ticket, answer, progress=progress)) as ended:
                async for chunk in ended:
                    yield chunk
    except TimeoutError as e:
        raise AssistantUpstreamError(
            "the answer exceeded its total deadline", reason="deadline"
        ) from e
    except httpx.HTTPStatusError as e:
        # The provider refused or failed the request: its status is what an operator acts on
        # (the HTTP route logs the field refused, `agent_http._log_refusal`). A 4xx but a
        # timeout or a rate limit refuses the request itself (a parameter, a key, a model),
        # which the same request meets again until the configuration changes.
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


async def _ended(ticket: Ticket, answer: Answer, *, progress: bool) -> AsyncGenerator[bytes]:
    """The stream's last events once the native runtime's ended: `loom.text_done` (with
    `progress` only), the checks' `loom.citations`, then `[DONE]`."""
    try:
        if progress:
            yield _event("loom.text_done", answer.run_id)
        yield await _checked(ticket, answer)
        yield b"data: [DONE]\n\n"
    finally:
        # The checks give the slot back before their event goes out, so the next question
        # never finds it held; this covers a caller that leaves at `loom.text_done`.
        ticket.release()


async def _checked(ticket: Ticket, answer: Answer) -> bytes:
    """Take the final text's checks inside the answer's slot, then emit citations,
    support, accumulated tool steps and whether the answer's run takes a label. Release
    the slot after these checks, then write the answer's record (`_record`), so a client
    that labels the run once this event arrives finds it. A verified
    citation carries the display fields of the item it matched, completed from its
    document's live row (`citation_rows.fill`). A citation whose source this answer did
    not read, whose quote is not in what it read, or whose provider span quotes text its
    result does not hold, is marked with the reason, and leaves the answer unsupported
    unless another citation verified; a name the build neither serves nor documents is
    listed and makes it unsupported. Neither withholds its text, except under
    `require_quotes`: a doc, memory or live citation still unverified then refuses the
    answer, as does an answer whose checks never ran."""
    try:
        checked = answer.state.checked if answer.state else None
        if checked is None:
            raise AssistantUpstreamError(
                "the answer ended without its checks", reason="unverified_citation"
            )
        if ticket.require_quotes and any(
            c.kind in QUOTED_KINDS and not c.verified for c in checked.citations
        ):
            raise AssistantUpstreamError(
                "the answer holds a citation without a verified quote",
                reason="unverified_citation",
            )
        text = "".join(answer.text)
        receipts = answer.state.receipts if answer.state else []
        answer.citations, answer.unknown_names = checked.citations, checked.unknown_names
        await citation_rows.fill(ticket.org, ticket.members, answer.citations)
        answer.support = evidence.support(
            text, receipts, answer.citations, unknown_names=answer.unknown_names
        )
        steps = {"steps": _steps(answer)}
    finally:
        ticket.release()
    await _record(ticket, answer)
    return _event(
        "loom.citations",
        answer.run_id,
        citations=[c.model_dump(mode="json") for c in answer.citations],
        support=answer.support,
        unknown_names=answer.unknown_names,
        **read_echo(answer),
        **feedback_echo(answer),
        **steps,
    )


async def _record(ticket: Ticket, answer: Answer) -> None:
    """Write the record of an answer that streamed whole, so its run takes a label, and
    note on `answer` whether it was written, with the note bound then. A recorded answer
    credits the items it quoted against its run (`answer_record.credit_quotes`). A
    mirrored answer is private to its session and never recorded. A record lost to an
    unfolded asker, a live replica below the table's migration, the time bound or a failed
    write is logged and counted, and never fails the answer."""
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
            if recorded:
                answer_record.credit_quotes(event, asker=ticket.asker_labeler)
            else:
                metrics.record_answer_record_failure()
        except Exception as e:  # noqa: BLE001 — a lost answer record must not fail the answer
            log.warning("answer record not written: %s", type(e).__name__)
            metrics.record_answer_record_failure()
    answer.feedback_recorded = recorded
    answer.feedback_note_chars = settings.answer_feedback_note_chars if recorded else 0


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
    declared: Sequence[str] | None = None,
    answer_reach: reach.Reach | None = None,
    live: bool | None = None,
    citation_retry: bool = True,
    require_quotes: bool = False,
) -> Answer:
    """One whole answer, for `assistant.ask`, over the `declared` namespaces besides
    `namespace` under the request's bound reach `answer_reach`, with its `live` and
    citation options."""
    kept = admitted_messages(messages)
    await authorize(auth, org, namespace)
    ticket = await open_answer(
        auth,
        org,
        namespace,
        declared=declared,
        answer_reach=answer_reach,
        live=live,
        citation_retry=citation_retry,
        require_quotes=require_quotes,
    )
    answer = Answer(mirrored=ticket.mirrored)
    with request_tail.publication_group() as publication:
        try:
            async for _ in stream(ticket, kept, answer):
                pass
        finally:
            # A failed charge also releases the slot; a second release does nothing.
            ticket.release()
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
