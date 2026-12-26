"""SDK exception hierarchy mirroring server error codes."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal, cast, get_args

from loom.ops import REASON_CLASSES

#: Whose move an error is (`LoomError.category`).
ErrorCategory = Literal["input", "auth", "capacity", "dependency", "configuration", "internal"]


class LoomError(Exception):
    """Base class for all SDK errors.

    `code` is the server's `detail.code`; `request_id` is the `X-Request-Id`
    the server echoed (or the one this SDK sent), so a failure can be found
    in the server's ledger. `status` is the HTTP status, 0 when the request
    never got a response. `detail` is the server's `detail` object — `code`,
    `message` and whatever the error adds (`errors`, `table`,
    `retry_after_s`, …); `{}` when the response carried none.
    """

    code: str = "INTERNAL_ERROR"
    request_id: str = ""
    status: int = 0
    detail: dict[str, Any]
    #: The SDK's own `(category, retryable)` for this error, used when the server's
    #: `detail` names none.
    _sdk_class: tuple[ErrorCategory, bool] | None = None

    def __init__(self, *args: object) -> None:
        super().__init__(*args)
        self.detail = {}

    @property
    def category(self) -> ErrorCategory:
        """Whose move it is: the server's `detail.category` (`input`, `auth`,
        `capacity`, `dependency`, `configuration` or `internal`), else the SDK's own
        classing (the Errors section of the Python SDK reference)."""
        named = self.detail.get("category")
        if named in get_args(ErrorCategory):
            return cast(ErrorCategory, named)
        return _fallback_class(self)[0]

    @property
    def retryable(self) -> bool:
        """The server's `detail.retryable`: resending the same request unchanged
        can succeed later. Else the SDK's own classing, as for `category`."""
        named = self.detail.get("retryable")
        return named if isinstance(named, bool) else _fallback_class(self)[1]

    @property
    def reason(self) -> str:
        """The server's `detail.reason`: which refusal of its code this is, the word to
        branch on (`docs/reference/errors.md` lists each with its next step); '' when the
        body names none."""
        named = self.detail.get("reason")
        return named if isinstance(named, str) else ""


class ValidationError(LoomError):
    code = "VALIDATION_FAILED"


class LabelRefused(ValidationError):
    """422 VALIDATION_FAILED whose `reason` refuses a write for the label the server would
    store it under (`derivation_required`, `derivation_unknown`, `derived_from_mirror`,
    `label_too_wide`): nothing was stored. `namespaces` names the namespaces the write
    read, as the body lists them; empty when it names none."""

    namespaces: tuple[str, ...] = ()


class SecretRefused(ValidationError):
    """422 SECRET_REFUSED — a document write's text holds a credential-shaped value and
    the secret policy that applies to it is `refuse`; nothing was stored. `detail.kinds`
    names the detector kinds, never the values, and `detail.entry` the refused entry of a
    bulk write. A ValidationError, so a caller that catches that one still does."""

    code = "SECRET_REFUSED"


class AuthInvalid(LoomError):
    code = "AUTH_INVALID"


#: The reason of a token exchange refused because the person must approve the bot again.
DELEGATION_REQUIRED = "delegation_required"


class DelegationRequired(AuthInvalid):
    """The person has not approved the bot, or their consent ended: raised by
    `agent.delegation.token_for`, and for any answer whose `reason` is
    `delegation_required`. Show them `consent_link`, to them alone; '' when the server
    signed none. The message never holds the link, and no client renews a token or resends
    the call for it."""

    def __init__(self, message: str, *, consent_link: str = "") -> None:
        super().__init__(message)
        self.consent_link = consent_link
        self.detail = {"reason": DELEGATION_REQUIRED, "consent_link": consent_link}


def delegation_required(body: bytes) -> bool:
    """Whether an error answer's body refuses for a consent only the person can give
    (`reason` `delegation_required` under `AUTH_INVALID`, as `from_response` classes it): a
    renewed token or a resend cannot pass it, so a 401 of this reason ends the call."""
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return (
        isinstance(detail, dict)
        and _reason_class(str(detail.get("reason") or ""), str(detail.get("code") or ""))
        is DelegationRequired
    )


class AuthInsufficient(LoomError):
    code = "AUTH_INSUFFICIENT"


class NotFound(LoomError):
    code = "RESOURCE_NOT_FOUND"


class BackendUnavailable(LoomError):
    code = "BACKEND_UNAVAILABLE"


#: 5xx codes never resent, with their category: a deployment's configuration (the
#: operator's fix is named in the error, /v1/health or loom doctor), a model call that names
#: no customer (a server path to fix, not a passing fault), a write already committed
#: whose rows are still on their way, and a model provider past the server's retry share
#: (a resend adds to the load the share sheds).
_NEVER_RETRIED: Mapping[str, ErrorCategory] = {
    "ANALYSIS_UNAVAILABLE": "configuration",
    "ASSISTANT_UNAVAILABLE": "configuration",
    "CODED_WIDTH_MISMATCH": "configuration",
    "EGRESS_REFUSED": "configuration",
    "GATEWAY_REQUIRED": "configuration",
    "MODEL_CALL_UNATTRIBUTED": "internal",
    "MODEL_ENDPOINT_INSECURE": "configuration",
    "PUBLICATION_PENDING": "dependency",
    "RETRY_BUDGET_EXHAUSTED": "dependency",
    "TENANCY_REFUSED": "configuration",
}

#: The wait assumed when the server names none (or one past the cap).
DEFAULT_RETRY_AFTER_S = 1.0


class RateLimited(BackendUnavailable):
    """Rate-limited by the server.

    Subclasses BackendUnavailable so callers catching the broader class still
    match. Carries `retry_after_s` (from the server's Retry-After header) so
    retry layers can honor the server's hint.
    """

    code = "RATE_LIMITED"
    retry_after_s: float = DEFAULT_RETRY_AFTER_S

    def __init__(self, message: str = "", retry_after_s: float = DEFAULT_RETRY_AFTER_S) -> None:
        super().__init__(message or f"rate-limited; retry-after={retry_after_s:g}s")
        self.retry_after_s = retry_after_s


class Overloaded(BackendUnavailable):
    """503 OVERLOADED — the server was too busy: every pooled ClickHouse connection of
    the serving process was busy for longer than its slot wait, or a lock or claim
    (such as a namespace's definition promotion) stayed held past its wait. Retry after
    `retry_after_s`; a client that spreads its calls or lowers its concurrency stops
    seeing it."""

    code = "OVERLOADED"
    retry_after_s: float = DEFAULT_RETRY_AFTER_S

    def __init__(self, message: str = "", retry_after_s: float = DEFAULT_RETRY_AFTER_S) -> None:
        super().__init__(message or f"server overloaded; retry-after={retry_after_s:g}s")
        self.retry_after_s = retry_after_s


class IdempotentInProgress(BackendUnavailable):
    """503 IDEMPOTENT_IN_PROGRESS — the first request with this
    Idempotency-Key still runs. Retried after `retry_after_s` (the transport
    does, for an idempotent op); the retry gets the first request's answer."""

    code = "IDEMPOTENT_IN_PROGRESS"
    retry_after_s: float = DEFAULT_RETRY_AFTER_S

    def __init__(self, message: str = "", retry_after_s: float = DEFAULT_RETRY_AFTER_S) -> None:
        super().__init__(message or f"request still running; retry-after={retry_after_s:g}s")
        self.retry_after_s = retry_after_s


class BackendTimeout(BackendUnavailable):
    """504 BACKEND_TIMEOUT — a ClickHouse statement behind the call ran past
    its class deadline and was not retried."""

    code = "BACKEND_TIMEOUT"


class SchemaPending(BackendUnavailable):
    """503 SCHEMA_PENDING — the call needed a table that a migration the
    server's build carries has not yet been applied to its ClickHouse.
    `detail` names `table` and `migration`; retry once the
    service has migrated."""

    code = "SCHEMA_PENDING"


class CodedWidthMismatch(BackendUnavailable):
    """503 CODED_WIDTH_MISMATCH — the server's embedder writes vectors of a width
    its coded vector tables do not take; `/v1/health` says how to fix it."""

    code = "CODED_WIDTH_MISMATCH"


#: `code` of a `BackendUnavailable` for a request that got no complete response:
#: the server could not be reached, the request could not be sent, or the call may
#: have run (cut off, broken off or timed out); `.retryable` says which.
NETWORK_ERROR_CODE = "NETWORK"
#: `code` of a `LoomError` for a 2xx whose body is not a JSON object — a proxy
#: or gateway page, most often. Not retried: the server may have acted.
INVALID_RESPONSE_CODE = "INVALID_RESPONSE"


def _set_sdk_class(err: LoomError, category: ErrorCategory, retryable: bool) -> None:
    """Give `err` the SDK's own class, used when the server's `detail` names none."""
    err._sdk_class = (category, retryable)


def _busy(message: str, status: int) -> BackendUnavailable:
    """A sign-in answer that can pass later (a 429 or a 5xx), classed retryable."""
    err = BackendUnavailable(message)
    _set_sdk_class(err, "capacity" if status == 429 else "dependency", True)
    return err


def _fallback_class(e: LoomError) -> tuple[ErrorCategory, bool]:
    """The class of an error whose body names none: one the SDK raised itself (no
    response, an unreadable answer, a call it could not send), a code the SDK never
    retries, else the server's rule by HTTP status (a proxy's page, or a server
    without the fields)."""
    if e._sdk_class is not None:
        return e._sdk_class
    if e.code == NETWORK_ERROR_CODE:
        return "dependency", False
    if e.code == INVALID_RESPONSE_CODE:
        return "internal", False
    if e.code in _NEVER_RETRIED:
        return _NEVER_RETRIED[e.code], False
    status = e.status
    if status == 0:
        # Raised before the call was sent: a service the SDK needed first (an identity
        # provider, a secret store) is down, the caller is not signed in, or the call
        # itself is wrong.
        if isinstance(e, BackendUnavailable):
            return "dependency", True
        if isinstance(e, (AuthInvalid, AuthInsufficient)):
            return "auth", False
        return "input", False
    if status in (401, 403):
        return "auth", False
    if status in (408, 429):
        return "capacity", True
    if status in (502, 503, 504):
        return "dependency", True
    if status >= 500:
        return "internal", False
    return "input", False


class PastTimeNotAnswered(LoomError):
    """A request asked an op for another time (`known_as_of`, `as_of` or `version`) and
    the answer carries no coverage block for that time: the server that answered did not
    read the time field, as an older build during a rolling upgrade does not, and served
    today's state. The answer is not one for the time asked; send the request again.
    `.fields` names the time fields the request sent."""

    code = "PAST_TIME_NOT_ANSWERED"
    _sdk_class = ("dependency", True)
    fields: tuple[str, ...] = ()

    def __init__(self, message: str = "", fields: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.fields = fields


class NotAppliedError(LoomError):
    """A field the call sent was not applied: the server that answered does not know it,
    as an older build does during a rolling upgrade. `.fields` names them (`.field` the
    first); `.stored` is True when the call was a write the server made without them. The
    SDK raises it on a 2xx answer (`loom._not_applied.check_applied`); retryable only when
    nothing was stored. `.answer` is that 2xx answer where the caller needs it because the
    write stands, such as a minted token, which no later call shows again; else None."""

    code = "NOT_APPLIED"
    fields: tuple[str, ...] = ()
    stored: bool = False
    answer: dict[str, Any] | None = None

    def __init__(
        self,
        message: str = "",
        fields: tuple[str, ...] = (),
        stored: bool = False,
        answer: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.fields = fields
        self.stored = stored
        self.answer = dict(answer) if answer is not None else None
        _set_sdk_class(self, "dependency", not stored)

    @property
    def field(self) -> str:
        return self.fields[0] if self.fields else ""


class OlderReplicaError(NotAppliedError):
    """A write sent `expected_revision` and the server that answered did not check it: it
    stored the write unguarded (an older replica during a rolling upgrade). Read the
    document back and compare its revision and hash with what you meant to write."""

    code = "GUARD_NOT_APPLIED"


class PrivateNotKept(NotAppliedError):
    """A `memory.set` or `memory.pin` with `private=True` was stored as a memory every reader
    of its namespace sees: the server that answered keeps no private notes (an older replica
    during a rolling upgrade). The message names the namespace and the key: delete the memory
    there, or tell the person it is not private."""

    code = "PRIVATE_NOT_KEPT"


class IdempotentConflict(LoomError):
    """An Idempotency-Key was reused with a different request body."""

    code = "IDEMPOTENT_CONFLICT"


class PreconditionFailed(LoomError):
    """An if_match_sha256 (or a definition's approved_sha256) precondition didn't
    match the live row's hash, or an erasure landed while a namespace.restore ran
    (retry the restore; no hash).

    A mismatch carries the server's current hash in `.current_sha256` so a caller
    can re-read and retry without an extra get round-trip. It is empty for a row
    graded `high`, on every op: read the row by key and retry with the hash that
    read returns. For `memory.verify` and a definition's `approved_sha256`, read
    the current text again and attest or approve that: never resend
    `.current_sha256` unseen. Any 409 the SDK has no class for (such as
    `DEFINITION_NAME_TAKEN`) arrives as this class, with no hash: check `.code`.

    A write under a pinned key (`PINNED_CONFLICT`) has `.next` and `.rejected_on` as
    `Locked` has them for a protected memory: the call that asks a person for the change,
    or the day a person rejected it. Neither is set when nothing can be asked.
    """

    code = "PRECONDITION_FAILED"
    current_sha256: str = ""
    next: dict[str, Any] | None = None
    rejected_on: str = ""

    def __init__(self, message: str = "", current_sha256: str = "") -> None:
        super().__init__(message)
        self.current_sha256 = current_sha256


class Locked(LoomError):
    """423 LOCKED: nothing was stored because what the call changes is locked. A memory
    under a lock names `.refused_action`; only its user unlocks it. A memory only a person
    changes (`.reason == "memory_protected"`) names `.memory_key`, `.version` and
    `.refused_action`; `.next` is the call (`op` and `arguments`) that asks a person for the
    change, and None with `.rejected_on` when a person already rejected it. A document a person
    protected, or an address under a protected prefix (`.reason == "document_protected"`),
    names `.protected_by`, `.protected_at`, `.refused_action` and `.prefix` (the whole
    namespace's is '', and `.detail["prefix"]` is None when no prefix covers it): leave
    it and tell the user. A document mirrored from a repository file names `.repo` and
    `.repo_path`, the file to edit and commit instead. Each attribute is the error's
    `detail` field of that name, '' (0 for `.version`, None for `.next`) when it has none:
    `.reason`, `.protected_by`, `.protected_at`, `.refused_action`, `.prefix`, `.repo`,
    `.repo_path`, `.memory_key`, `.version`, `.next`, `.rejected_on`."""

    code = "LOCKED"
    protected_by: str = ""
    protected_at: str = ""
    refused_action: str = ""
    prefix: str = ""
    repo: str = ""
    repo_path: str = ""
    memory_key: str = ""
    version: int = 0
    next: dict[str, Any] | None = None
    rejected_on: str = ""


#: The `detail` fields `from_response` copies onto a `Locked` error as text; `rejected_on`
#: is set with `next`, for `PreconditionFailed` too.
_LOCKED_FIELDS = (
    "protected_by",
    "protected_at",
    "refused_action",
    "prefix",
    "repo",
    "repo_path",
    "memory_key",
)


class WrongCell(PreconditionFailed):
    """The org the call acts in lives in another cell of this deployment: nothing was
    written. `.cell` names that cell when the server knows it ('' otherwise), `.org` the
    org, `.host` the host to call where the server knows it, and `.reason` why the org is
    not here: `moved` (it moved to that cell), `incoming` (it is moving here and is still
    served there), '' otherwise. `GET /cells/lookup?org=` on the router gives a cell's
    host."""

    code = "WRONG_CELL"
    org: str = ""
    cell: str = ""
    host: str = ""
    reason: str = ""


class OrgMoving(BackendUnavailable):
    """503 ORG_MOVING: the org the call acts in is moving between cells and the cell refuses
    the call for now. The refused write was not made, though what the call wrote before it
    may have landed. Retry after `.retry_after_s`: once the move ends the call is served, or
    answers `WrongCell` naming the org's new cell. `.state` names the move's step."""

    code = "ORG_MOVING"
    retry_after_s: float = DEFAULT_RETRY_AFTER_S
    org: str = ""
    state: str = ""


class AnswerAlreadyStarted(PreconditionFailed):
    """409 ANSWER_ALREADY_STARTED: an assistant answer with this request's turn key is
    running (`.reason == "running"`) or completed within the server's turn-key window
    (`"completed"`), and nothing ran. `.run_id` names that answer ('' when the server
    could not tell): use it rather than asking again."""

    code = "ANSWER_ALREADY_STARTED"
    run_id: str = ""


ERROR_CODES: dict[str, type[LoomError]] = {
    "VALIDATION_FAILED": ValidationError,
    "SECRET_REFUSED": SecretRefused,
    "AUTH_INVALID": AuthInvalid,
    "AUTH_INSUFFICIENT": AuthInsufficient,
    "RESOURCE_NOT_FOUND": NotFound,
    "RATE_LIMITED": RateLimited,
    "BACKEND_UNAVAILABLE": BackendUnavailable,
    "OVERLOADED": Overloaded,
    "BACKEND_TIMEOUT": BackendTimeout,
    "SCHEMA_PENDING": SchemaPending,
    "CODED_WIDTH_MISMATCH": CodedWidthMismatch,
    "IDEMPOTENT_CONFLICT": IdempotentConflict,
    "IDEMPOTENT_IN_PROGRESS": IdempotentInProgress,
    "PRECONDITION_FAILED": PreconditionFailed,
    "LOCKED": Locked,
    # Document drafts: one draft too many for an author or a namespace, and a publish of a
    # draft a newer revision overtook. Both are 409s; `.code` tells them apart.
    "DRAFT_LIMIT": PreconditionFailed,
    "DRAFT_OUTDATED": PreconditionFailed,
    # A private note that was not saved (the token cannot keep one, or the person's own
    # namespace holds the key for something else) or not moved (the team holds the key).
    "PRIVATE_UNAVAILABLE": AuthInsufficient,
    "KEY_IN_USE": PreconditionFailed,
    "KEY_TAKEN": PreconditionFailed,
    # A change asked of a person: a memory an agent may change itself, a queue that is
    # full, and a decision on a memory that changed since (`.detail["current"]` is it now).
    "NOT_PROTECTED": PreconditionFailed,
    "CHANGE_REQUEST_LIMIT": RateLimited,
    "MEMORY_MOVED": PreconditionFailed,
    "WRONG_CELL": WrongCell,
    "ORG_MOVING": OrgMoving,
    "ANSWER_ALREADY_STARTED": AnswerAlreadyStarted,
    # The store refused an override: no precondition, and not retried.
    "OVERRIDE_NOT_STORED": LoomError,
}


# HTTP status → error class when the body carries no `detail.code` (a route the
# server does not have answers FastAPI's plain `{"detail": "Not Found"}`; a
# proxy may answer text). Mirrors the TypeScript SDK's `errorFromResponse`.
_STATUS_CLASSES: dict[int, type[LoomError]] = {
    400: ValidationError,
    401: AuthInvalid,
    403: AuthInsufficient,
    404: NotFound,
    409: PreconditionFailed,
    412: PreconditionFailed,
    422: ValidationError,
    423: Locked,
}


#: The SDK classes a refusal reason names (`loom.ops.REASON_CLASSES`).
_SDK_CLASSES: dict[str, type[LoomError]] = {
    "DelegationRequired": DelegationRequired,
    "LabelRefused": LabelRefused,
}


def _reason_class(reason: str, code: str) -> type[LoomError] | None:
    """The class of a refusal `reason` under `code`, when the reason has one of its own and
    the code is that class's: a reason under another code is another refusal."""
    cls = _SDK_CLASSES.get(REASON_CLASSES.get(reason, ""))
    return cls if cls is not None and cls.code == code else None


def from_response(
    payload: object,
    status: int | None = None,
    *,
    request_id: str = "",
    retry_after_s: float | None = None,
) -> LoomError:
    """The exception for a server error body: a `detail.reason` with a class of its
    own under its code picks that class (`DelegationRequired`, `LabelRefused`), else a
    known `detail.code` does, else the HTTP `status` (the table above; any other 5xx is
    `BackendUnavailable`), so a handler-specific code such as
    `PINNED_CONFLICT` or a proxy's error page still raises a class a caller
    can catch. A 429 is always `RateLimited`, a 5xx always a
    `BackendUnavailable`. `.code` keeps the server's code; `.detail` its
    detail object; `retry_after_s` lands on the classes that carry it."""
    detail = payload.get("detail") if isinstance(payload, dict) else None
    code = reason = ""
    if isinstance(detail, dict):
        code = str(detail.get("code") or "")
        reason = str(detail.get("reason") or "")
        message = str(detail.get("message", ""))
    elif isinstance(detail, str):
        message = detail
    else:
        message = str(payload)[:500]
    status = int(status or 0)
    cls = (
        _reason_class(reason, code)
        or ERROR_CODES.get(code)
        or _STATUS_CLASSES.get(status, LoomError)
    )
    if status == 429:
        cls = RateLimited
    elif status >= 500 and not issubclass(cls, BackendUnavailable):
        cls = BackendUnavailable
    code = code or cls.code
    err = cls(f"[{code}] {message}" if message else code)
    err.code = code
    err.status = status
    err.request_id = request_id
    if isinstance(detail, dict):
        err.detail = dict(detail)
    elif message:
        err.detail = {"message": message}
    if retry_after_s is not None and hasattr(err, "retry_after_s"):
        err.retry_after_s = float(retry_after_s)
    if "current_sha256" in err.detail and hasattr(err, "current_sha256"):
        err.current_sha256 = str(err.detail["current_sha256"])
    if isinstance(err, WrongCell):
        err.org = str(err.detail.get("org") or "")
        err.cell = str(err.detail.get("cell") or "")
        err.host = str(err.detail.get("host") or "")
        err.reason = str(err.detail.get("reason") or "")
    if isinstance(err, OrgMoving):
        err.org = str(err.detail.get("org") or "")
        err.state = str(err.detail.get("state") or "")
    if isinstance(err, AnswerAlreadyStarted):
        err.run_id = str(err.detail.get("run_id") or "")
    if isinstance(err, DelegationRequired):
        err.consent_link = str(err.detail.get("consent_link") or "")
    if isinstance(err, LabelRefused):
        listed = err.detail.get("namespaces")
        err.namespaces = tuple(str(n) for n in listed) if isinstance(listed, list) else ()
    if isinstance(err, Locked):
        for name in _LOCKED_FIELDS:
            setattr(err, name, str(err.detail.get(name) or ""))
        err.version = int(err.detail.get("version") or 0)
    if isinstance(err, Locked | PreconditionFailed):
        err.rejected_on = str(err.detail.get("rejected_on") or "")
        following = err.detail.get("next")
        err.next = following if isinstance(following, dict) else None
    return err
